"""Local direct-inference enrollment and fresh disposable VM provisioning.

No image import, model download, production mutation, automatic inference
or adoption of foreign runtime programs. Never accepts caller paths.
"""
from __future__ import annotations

import argparse
import grp
import json
import os
import pwd
import sys
from pathlib import Path
import platform
import stat
import subprocess

if __name__ == "__main__":
    sys.path.insert(0,str(Path(__file__).resolve().parent))

import awtserver_agent_pilot as pilot
import awtserver_agent_history_publisher as identities
import awtserver_agent_service_cycle as cycle
import awtserver_agent_service_broker as broker

BROKER_ACCOUNT = "awtserver-inference-broker"
WORKER_ACCOUNT = "awtserver-investigation"
BROKER_STATE = Path("/var/lib/awtserver-inference-vm/broker-state")
OWNER_STATE = Path("/var/lib/awtserver-inference-vm/owner-state")
RUNTIME_CODE = Path("/opt/awtserver-inference-vm")
UNITS = Path("/etc/systemd/system")
BROKER_SERVICE = "awtserver-inference-broker.service"
BROKER_SOCKET = "awtserver-inference-broker.socket"
OWNER_SERVICE = "awtserver-inference-owner.service"
OWNER_SOCKET = "awtserver-inference-owner.socket"
UNIT_NAMES = (BROKER_SERVICE,BROKER_SOCKET,OWNER_SERVICE,OWNER_SOCKET)


def unit_payloads(worker_uid,broker_uid):
    for uid in (worker_uid,broker_uid):
        if type(uid) is not int or uid<=0 or uid in (65532,65534):
            raise ValueError("Dedicated identities required")
    if worker_uid==broker_uid:
        raise ValueError("Worker and broker must differ")
    broker_service = f"""[Unit]
Description=Awtserver disposable VM inference broker

[Service]
User={BROKER_ACCOUNT}
Group={BROKER_ACCOUNT}
UMask=0077
ExecStart=/usr/bin/python3 -I -B {RUNTIME_CODE}/awtserver_agent_service_broker.py --state-dir {BROKER_STATE} --worker-uid {worker_uid} --mode direct --vm-owner
NoNewPrivileges=yes
CapabilityBoundingSet=
ProtectSystem=strict
ProtectHome=yes
PrivateDevices=yes
PrivateTmp=yes
PrivateNetwork=yes
RestrictAddressFamilies=AF_UNIX
ReadWritePaths={BROKER_STATE}
InaccessiblePaths=-/docker -/srv -/mnt -/media -/run/docker.sock -/run/containerd/containerd.sock -/var/lib/docker -/var/lib/containerd -/var/lib/awtserver-investigation -/var/lib/awtserver-notify -/var/lib/awtserver-agent -{OWNER_STATE}
MemoryMax=128M
TasksMax=16
"""
    owner_service = f"""[Unit]
Description=Awtserver disposable VM guarded inference owner

[Service]
User=root
Group=root
UMask=0077
ExecStart=/usr/bin/python3 -I -B {RUNTIME_CODE}/awtserver_agent_runtime_owner_vm.py --confirm-vm --broker-uid {broker_uid}
NoNewPrivileges=yes
ProtectHome=yes
PrivateTmp=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK
InaccessiblePaths=-/docker -/srv -/mnt -/media -/var/lib/awtserver-investigation -/var/lib/awtserver-notify -/var/lib/awtserver-agent -{BROKER_STATE}
"""
    def socket_payload(path,group,service):
        return f"""[Unit]
Description=Awtserver disposable VM restricted inference socket

[Socket]
ListenSequentialPacket={path}
SocketUser=root
SocketGroup={group}
SocketMode=0660
DirectoryMode=0755
Accept=no
Service={service}
RemoveOnStop=yes

[Install]
WantedBy=sockets.target
"""
    return {BROKER_SERVICE:broker_service.encode("ascii"),
            OWNER_SERVICE:owner_service.encode("ascii"),
            BROKER_SOCKET:socket_payload(cycle.SOCKET,WORKER_ACCOUNT,BROKER_SERVICE).encode("ascii"),
            OWNER_SOCKET:socket_payload(broker.VM_OWNER_SOCKET,BROKER_ACCOUNT,OWNER_SERVICE).encode("ascii")}


def guard():
    pilot.apply_guard(True)
    if platform.node()!="awtserver-agent-test" or platform.machine()!="x86_64":
        raise ValueError("Expected designated disposable VM")


def check_socket(path,gid):
    broker.trusted_endpoint(path)
    info=path.lstat()
    if (info.st_uid,info.st_gid,stat.S_IMODE(info.st_mode))!=(0,gid,0o660):
        raise ValueError("Unexpected enrolled inference socket ownership")


def check_unit(unit,raw,*,active=True):
    if unit not in UNIT_NAMES:
        raise ValueError("Unknown inference unit")
    if pilot.trusted_bytes(UNITS/unit)!=raw:
        raise ValueError("Inference unit bytes differ from reviewed contract")
    result=pilot.run("/usr/bin/systemctl","--system","--no-pager","--no-ask-password","--all",
                     "show","--property=Id,Names,LoadState,FragmentPath,DropInPaths,NeedDaemonReload,ActiveState,UnitFileState,MainPID",
                     "--",unit)
    row=dict(line.split("=",1) for line in result.splitlines() if "=" in line)
    if (row.get("Id")!=unit or row.get("Names")!=unit or row.get("LoadState")!="loaded"
            or row.get("FragmentPath")!=str(UNITS/unit) or row.get("DropInPaths")!=""
            or row.get("NeedDaemonReload")!="no"):
        raise ValueError("Inference unit identity uncertain")
    if unit.endswith(".socket") and row.get("ActiveState")!=("active" if active else "inactive"):
        raise ValueError("Inference listener not active")
    if unit.endswith(".socket") and row.get("UnitFileState")!="disabled":
        raise ValueError("Unexpected boot enrollment for inference listener")
    if unit.endswith(".service"):
        if row.get("ActiveState") not in (("inactive","active") if active else ("inactive",)):
            raise ValueError("Inference service state uncertain")
        if not active and row.get("MainPID")!="0":
            raise ValueError("Inference service still executing")
    return row


def verify(*,active=True):
    guard()
    worker_uid,worker_gid=identities.dedicated_identity(WORKER_ACCOUNT)
    broker_uid,broker_gid=identities.dedicated_identity(BROKER_ACCOUNT)
    if worker_uid==broker_uid or worker_gid==broker_gid:
        raise ValueError("Inference identities overlap")
    identities.exact_directory(cycle.STATE,worker_uid,worker_gid,0o700)
    identities.exact_directory(BROKER_STATE,broker_uid,broker_gid,0o700)
    identities.exact_directory(OWNER_STATE,0,0,0o700)
    identities.exact_directory(RUNTIME_CODE,0,0,0o755)
    # Pin all source modules to the same reviewed command package or
    # checkout; verify exact bytes, not just root ownership. The existing
    # owner checks the pinned local model/image and hard runtime guard.
    from awtserver_agent_runtime_vm import MODULES
    modules=set(MODULES)|{"awtserver_agent_runtime_owner_vm.py"}
    root=pilot.ROOT
    source=root/"awtserver" if (root/"awtserver").is_dir() else root
    if {p.name for p in RUNTIME_CODE.iterdir()}!=modules:
        raise ValueError("Unexpected runtime owner inventory")
    for module in modules:
        raw=pilot.trusted_bytes(source/module)
        if pilot.trusted_bytes(RUNTIME_CODE/module)!=raw:
            raise ValueError("Runtime owner source mismatch")
    for unit,raw in unit_payloads(worker_uid,broker_uid).items():
        check_unit(unit,raw,active=active)
    if active:
        check_socket(cycle.SOCKET,worker_gid)
        check_socket(broker.VM_OWNER_SOCKET,broker_gid)
    else:
        if any(os.path.lexists(path) for path in (cycle.SOCKET,broker.VM_OWNER_SOCKET)):
            raise ValueError("Unexpected stopped inference endpoint")
        for unit in UNIT_NAMES:
            obj="/org/freedesktop/systemd1/unit/"+unit.replace("-","_2d").replace(".","_2e")
            raw=pilot.run("/usr/bin/busctl","--system","--no-pager","--timeout=5s",
                          "get-property","org.freedesktop.systemd1",obj,"org.freedesktop.systemd1.Unit","Job")
            if raw not in ('(uo) 0 "/"\n',f'(uo) 0 "{obj}"\n'):
                raise ValueError("Pending inference unit job")
    if os.path.lexists(BROKER_STATE/broker.MARKER) or os.path.lexists(OWNER_STATE/"owner-pending"):
        raise ValueError("Unresolved runtime reservation")
    return {"direct_enrollment_verified":True,"production_authorized":False,
            "model_execution_verified":False}

RECEIPT = OWNER_STATE.parent/"provision-receipt.json"


def source_payloads():
    from awtserver_agent_runtime_vm import MODULES
    root=pilot.ROOT
    source=root/"awtserver" if (root/"awtserver").is_dir() else root
    result={}
    for module in sorted(set(MODULES)|{"awtserver_agent_runtime_owner_vm.py"}):
        raw=pilot.trusted_bytes(source/module)
        compile(raw,module,"exec")
        result[module]=raw
    return result


def runtime_prerequisites():
    # Read-only checks against the exact already staged VM runtime.
    import awtserver_agent_runtime_vm as runtime
    runtime.guard(True)
    runtime.model_directory()
    with runtime.runtime_lock():
        if runtime.docker("info","--format","{{.CgroupVersion}}").strip()!=b"2":
            raise ValueError("Expected cgroup v2 runtime")
        runtime.staged_image()
        if runtime.matching_ids():
            raise ValueError("Existing inference container; preserve for reconciliation")


def absent():
    for path in (RUNTIME_CODE,BROKER_STATE,OWNER_STATE,RECEIPT,cycle.SOCKET.parent,
                 broker.VM_OWNER_SOCKET.parent,*(UNITS/u for u in UNIT_NAMES)):
        if os.path.lexists(path):
            raise ValueError("Existing runtime provisioning artifact; refuse adoption")
        pilot.trusted_directory(path.parent)
    for lookup in (pwd.getpwnam,grp.getgrnam):
        try:
            lookup(BROKER_ACCOUNT)
        except KeyError:
            continue
        raise ValueError("Existing broker identity")
    paths=pilot.run("/usr/bin/systemd-analyze","unit-paths").splitlines()
    if not paths or any(not Path(path).is_absolute() for path in paths):
        raise ValueError("Invalid unit lookup paths")
    for unit in UNIT_NAMES:
        for path in paths:
            if os.path.lexists(Path(path)/unit) or os.path.lexists(Path(path)/(unit+".d")):
                raise ValueError("Existing inference unit or override")
        row=pilot.run("/usr/bin/systemctl","show","--property=LoadState,ActiveState,FragmentPath,DropInPaths",
                      "--",unit)
        values=dict(line.split("=",1) for line in row.splitlines() if "=" in line)
        if (values.get("LoadState")!="not-found" or values.get("ActiveState")!="inactive"
                or values.get("FragmentPath") or values.get("DropInPaths")):
            raise ValueError("Existing or uncertain inference unit")


def create_directory(path,uid,gid,mode):
    path.mkdir(mode=mode)
    os.chown(path,uid,gid)
    path.chmod(mode)
    pilot.sync_directory(path.parent)


def receipt_value():
    worker_uid,worker_gid=identities.dedicated_identity(WORKER_ACCOUNT)
    broker_uid,broker_gid=identities.dedicated_identity(BROKER_ACCOUNT)
    values={}
    for name,path in (("worker",cycle.STATE),("broker",BROKER_STATE),("owner",OWNER_STATE)):
        info=path.stat()
        values[name]=[info.st_dev,info.st_ino,info.st_uid,info.st_gid]
    return {"format":1,"worker_uid":worker_uid,"worker_gid":worker_gid,
            "broker_uid":broker_uid,"broker_gid":broker_gid,"state_identity":values,
            "code":{name:pilot.digest(raw) for name,raw in source_payloads().items()},
            "units":{name:pilot.digest(raw) for name,raw in unit_payloads(worker_uid,broker_uid).items()}}


def verify_receipt():
    raw=pilot.trusted_bytes(RECEIPT)
    info=RECEIPT.lstat()
    if info.st_gid!=0 or stat.S_IMODE(info.st_mode)!=0o600:
        raise ValueError("Unexpected provisioning receipt permissions")
    if json.loads(raw,object_pairs_hook=identities.readonly.native._unique_pairs)!=receipt_value():
        raise ValueError("Runtime provisioning receipt changed")


def provision(confirmed):
    if not confirmed:
        raise ValueError("Explicit disposable VM confirmation required")
    guard()
    import awtserver_agent_components as components
    with pilot.lifecycle_lock():
        components.installed("investigation")
        components.stopped("investigation")
        worker_uid,worker_gid=identities.dedicated_identity(WORKER_ACCOUNT)
        identities.exact_directory(cycle.STATE,worker_uid,worker_gid,0o700)
        absent()
        data=source_payloads()
        runtime_prerequisites()
        # The exclusive code directory acts as a durable interruption gate.
        # No cleanup of partial provisioning, accounts, or model files.
        create_directory(RUNTIME_CODE,0,0,0o755)
        pilot.run("/usr/sbin/useradd","--system","--user-group","--no-create-home",
                  "--home-dir","/nonexistent","--shell","/usr/sbin/nologin",BROKER_ACCOUNT)
        uid,gid=identities.dedicated_identity(BROKER_ACCOUNT)
        if uid==worker_uid or gid==worker_gid:
            raise ValueError("Unexpected broker identity overlap")
        create_directory(BROKER_STATE,uid,gid,0o700)
        create_directory(OWNER_STATE,0,0,0o700)
        for name,raw in data.items():
            pilot.create_file(RUNTIME_CODE/name,raw)
        pilot.sync_directory(RUNTIME_CODE)
        units=unit_payloads(worker_uid,uid)
        for name,raw in units.items():
            pilot.create_file(UNITS/name,raw)
        pilot.sync_directory(UNITS)
        pilot.run("/usr/bin/systemd-analyze","verify","--man=no",*(str(UNITS/u) for u in units))
        pilot.run("/usr/bin/systemctl","daemon-reload")
        verify(active=False)
        # Private receipt contains only operational identities and code hashes.
        fd=os.open(RECEIPT,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"w",encoding="ascii") as stream:
            os.fchmod(stream.fileno(),0o600)
            json.dump(receipt_value(),stream,sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        pilot.sync_directory(RECEIPT.parent)
        verify_receipt()
        return {"provisioned":True,"sockets_started":False,"model_started":False,
                "production_authorized":False}


def activate(confirmed):
    if not confirmed:
        raise ValueError("Explicit disposable VM confirmation required")
    guard()
    import awtserver_agent_components as components
    with pilot.lifecycle_lock():
        components.installed("investigation")
        components.stopped("investigation")
        verify(active=False)
        verify_receipt()
        runtime_prerequisites()
        # Start listeners only. No automatic boot enrollment and no model
        # request; direct mode is separately selected by the operator.
        pilot.run("/usr/bin/systemctl","start","--",OWNER_SOCKET)
        pilot.run("/usr/bin/systemctl","start","--",BROKER_SOCKET)
        verify()
        verify_receipt()
        return {"sockets_started":True,"model_started":False,"boot_enabled":False,
                "production_authorized":False}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=("plan","provision","activate","verify"))
    parser.add_argument("--apply",action="store_true")
    parser.add_argument("--confirm-vm",action="store_true")
    args=parser.parse_args(argv)
    if args.apply and args.action not in ("provision","activate"):
        parser.error("Only provision or activate accepts apply")
    try:
        if args.action=="verify":
            if not args.confirm_vm:
                raise ValueError("Explicit disposable VM confirmation required")
            result=verify()
        elif args.apply:
            result={"provision":provision,"activate":activate}[args.action](args.confirm_vm)
        else:
            result={"action":args.action,"vm_only":True,"apply":False,
                    "requires_pre_staged_image_and_models":True,
                    "requires_installed_disabled_investigation":True,
                    "automatic_download":False,"production_authorized":False}
        print(json.dumps(result,sort_keys=True))
        return 0
    except (OSError,ValueError,TypeError,KeyError,RuntimeError,subprocess.SubprocessError):
        print("ERROR: inference provisioning refused; preserve existing state and evidence",file=sys.stderr)
        return 1


if __name__=="__main__":
    sys.exit(main())

