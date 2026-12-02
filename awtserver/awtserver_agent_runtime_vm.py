"""VM-only owner of a disposable pinned Ollama container.

This is an operator-owned one-shot acceptance path, not a privileged agent API.
Never invoke it from MCP, model output or an unprivileged worker. No downloads,
production installation, model-file writes, service enrollment or repairs.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import platform
import pwd
import re
import signal
import stat
import subprocess
import sys
import time
import uuid

# -I is used for the root entry point and the mount-namespace helper.
CODE = Path(__file__).resolve().parent
sys.path.insert(0, str(CODE))
from awtserver import apply_guard
import awtserver_agent_pilot as pilot
import awtserver_agent_service_broker as broker
import awtserver_agent_service_worker as worker
import awtserver_agent_service_ledger as ledger
import awtserver_agent_diagnostics as diag
import awtserver_agent_docker_inventory_vm as inventory
import awtserver_agent_docker_maintenance_vm as maintenance

IMAGE = "ollama/ollama@sha256:7e8c7ba387b11b09dcce1eff1118b1ab433564ed263434a7730c209f2ee346f4"
# Exact config ID independently observed on the pinned local registry image,
# before export. Offline Docker load need not preserve its registry digest.
STAGED_IMAGE_ID = "sha256:3b49fee2c2c39e1e57d90927cbf5eab16f5e9682ee45c6f5181887854c9fdc49"
MODELS = Path("/var/lib/awtserver-inference-vm/models")
NAME = "awtserver-inference-vm"
LABEL = "io.awtserver.inference-vm"
LOCK = Path("/run/lock/awtserver-inference-vm.lock")
RUNTIME_UID = 65532
LIMIT = 6 * 1024**3
LIFETIMES = {"direct": 240, "thinking": 540}
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}
DOCKER = ("/usr/bin/docker", "--host", "unix:///var/run/docker.sock")
CID = re.compile(r"[0-9a-f]{64}")
MODULES = ("awtserver.py", "awtserver_agent_pilot.py", "awtserver_agent_incidents.py",
           "awtserver_agent_diagnostics.py", "awtserver_agent_services.py",
           "awtserver_agent_service_ledger.py", "awtserver_agent_service_worker.py",
           "awtserver_agent_service_broker.py", "awtserver_agent_runtime_vm.py",
           "awtserver_agent_docker_inventory_vm.py", "awtserver_agent_docker_maintenance_vm.py",
           "awtserver_agent_docker_preview.py", "awtserver_agent_storage_pressure.py")
REFUSALS = (*worker.REFUSALS, subprocess.SubprocessError, RuntimeError)


def guard(confirmed):
    apply_guard(confirmed)
    if platform.node() != "awtserver-agent-test" or platform.machine() != "x86_64":
        raise ValueError("Expected designated x86_64 disposable agent VM")
    for module in MODULES:
        pilot.trusted_bytes(CODE / module)


def run(*args, timeout=20, data=None):
    return subprocess.run(args, input=data, capture_output=True, check=True,
                          timeout=timeout, env=ENV).stdout


def docker(*args, timeout=20):
    return run(*DOCKER, *args, timeout=timeout)


def model_directory():
    pilot.trusted_directory(MODELS.parent)
    info = MODELS.lstat()
    if (MODELS.resolve(strict=True) != MODELS or not stat.S_ISDIR(info.st_mode)
            or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (RUNTIME_UID, RUNTIME_UID, 0o700)):
        raise ValueError("Expected separately staged private VM model directory")


@contextmanager
def runtime_lock():
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("Unsafe runtime lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def container_args(mode, token, image=IMAGE):
    if image not in (IMAGE, STAGED_IMAGE_ID):
        raise ValueError("Unexpected image reference")
    if mode not in LIFETIMES or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("Invalid runtime enrollment")
    env = {"HOME": "/tmp", "OLLAMA_MODELS": "/models", "OLLAMA_HOST": "127.0.0.1:11434",
           "OLLAMA_NO_CLOUD": "1", "OLLAMA_NUM_PARALLEL": "1", "OLLAMA_MAX_LOADED_MODELS": "1",
           "OLLAMA_CONTEXT_LENGTH": "4096", "OLLAMA_KEEP_ALIVE": "0",
           "NVIDIA_VISIBLE_DEVICES": "void", "CUDA_VISIBLE_DEVICES": "-1",
           "ROCR_VISIBLE_DEVICES": "-1", "OLLAMA_VULKAN": "0"}
    args = ["create", "--pull", "never", "--platform", "linux/amd64", "--runtime", "runc",
            "--name", NAME, "--label", LABEL + "=" + token,
            "--label", "com.centurylinklabs.watchtower.enable=false",
            "--restart", "no", "--network", "none", "--user", "65532:65532",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--cpus", "2", "--memory", "6g", "--memory-swap", "6g", "--pids-limit", "256",
            "--log-driver", "none", "--mount", f"type=bind,src={MODELS},dst=/models,readonly"]
    for key, value in env.items():
        args.extend(("-e", key + "=" + value))
    # PID 1 is the image's timeout, not the host-side client. Its availability
    # and actual container exit at the deadline are mandatory VM acceptance.
    return args + ["--entrypoint", "timeout", image, "-k", "5s", str(LIFETIMES[mode]) + "s",
                   "ollama", "serve"]


def single_json(raw):
    result = diag.parse(raw)
    if type(result) is not list or len(result) != 1 or type(result[0]) is not dict:
        raise ValueError("Unexpected Docker inspection result")
    return result[0]


def local_image():
    info = single_json(docker("image", "inspect", IMAGE))
    if (info.get("Os") != "linux" or info.get("Architecture") != "amd64"
            or IMAGE not in (info.get("RepoDigests") or [])
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", info.get("Id", ""))):
        raise ValueError("Pinned image not locally verified")
    return info["Id"]


def staged_image():
    """Explicit VM-only import identity; never fall back from registry mode."""
    info = single_json(docker("image", "inspect", STAGED_IMAGE_ID))
    layers = info.get("RootFS", {}).get("Layers")
    if (info.get("Id") != STAGED_IMAGE_ID or info.get("Os") != "linux"
            or info.get("Architecture") != "amd64" or type(layers) is not list
            or not layers or not all(type(x) is str and re.fullmatch(r"sha256:[0-9a-f]{64}", x)
                                     for x in layers)):
        raise ValueError("Imported image identity not verified")
    # The content-addressed config ID binds the ordered RootFS diff IDs.
    return STAGED_IMAGE_ID


def matching_ids():
    raw = docker("ps", "-a", "--no-trunc", "--filter", f"name=^/{NAME}$", "--format", "{{.ID}}")
    ids = raw.decode("ascii").splitlines()
    if any(not CID.fullmatch(x) for x in ids):
        raise ValueError("Unexpected container listing")
    return ids


def owned(cid, token):
    if not CID.fullmatch(cid):
        raise ValueError("Invalid container ID")
    info = single_json(docker("inspect", "--type", "container", cid))
    if (info.get("Id") != cid or info.get("Name") != "/" + NAME
            or info["Config"]["Labels"].get(LABEL) != token):
        raise ValueError("Container identity mismatch")
    return info


def verify_config(info, image_id, mode):
    host = info["HostConfig"]
    config = info["Config"]
    if (info.get("Image") != image_id or config.get("User") != "65532:65532"
            or config.get("Entrypoint") != ["timeout"]
            or config.get("Cmd") != ["-k", "5s", str(LIFETIMES[mode]) + "s", "ollama", "serve"]
            or host.get("NetworkMode") != "none" or host.get("Privileged") is not False
            or host.get("Runtime") != "runc" or host.get("NanoCpus") != 2_000_000_000
            or host.get("Memory") != LIMIT or host.get("MemorySwap") != LIMIT
            or host.get("PidsLimit") != 256 or host.get("PortBindings")
            or host.get("Devices") or host.get("DeviceRequests") or host.get("CapAdd")
            or host.get("CapDrop") != ["ALL"]
            or not any(x in ("no-new-privileges", "no-new-privileges=true")
                       for x in (host.get("SecurityOpt") or []))
            or host["RestartPolicy"]["Name"] != "no"):
        raise ValueError("Unexpected container runtime policy")
    mounts = info.get("Mounts")
    if (type(mounts) is not list or len(mounts) != 1 or mounts[0].get("Type") != "bind"
            or mounts[0].get("Source") != str(MODELS) or mounts[0].get("Destination") != "/models"
            or mounts[0].get("RW") is not False):
        raise ValueError("Unexpected runtime mounts")


def verify_cgroup(pid):
    if type(pid) is not int or pid <= 1:
        raise ValueError("Unexpected container PID")
    proc = Path("/proc") / str(pid)
    entries = (proc / "cgroup").read_text().splitlines()
    if len(entries) != 1 or not entries[0].startswith("0::/"):
        raise ValueError("Requires unified cgroup v2")
    root = Path("/sys/fs/cgroup")
    cg = (root / entries[0][4:]).resolve(strict=True)
    if cg == root or not cg.is_relative_to(root):
        raise ValueError("Unexpected runtime cgroup")
    if (cg / "memory.max").read_text().strip() != str(LIMIT) or (cg / "memory.swap.max").read_text().strip() != "0":
        raise ValueError("Memory or swap policy not enforced")
    quota, period = (cg / "cpu.max").read_text().split()
    if int(period) <= 0 or int(quota) != 2 * int(period):
        raise ValueError("CPU policy not enforced")
    status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines() if ":" in line)
    if (status["Uid"].split() != [str(RUNTIME_UID)] * 4
            or status["Gid"].split() != [str(RUNTIME_UID)] * 4
            or int(status["CapEff"], 16) or status["NoNewPrivs"].strip() != "1"):
        raise ValueError("Unexpected runtime process authority")
    return cg


def wait_ready(cid):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            docker("exec", cid, "ollama", "list", timeout=3)
            return
        except subprocess.SubprocessError:
            time.sleep(1)
    raise ValueError("Ollama startup not verified")


def client_command(pid, mode):
    # nsenter changes only the network namespace. A separate mount namespace
    # masks host runtime sockets and devices before dropping all privileges.
    return ["/usr/bin/nsenter", "--target", str(pid), "--net", "--",
            "/usr/bin/unshare", "--mount", "--propagation", "private", "--",
            "/usr/bin/python3", "-I", "-B", str(CODE / "awtserver_agent_runtime_vm.py"),
            "_client", "--confirm-vm", "--mode", mode,
            "--parent-mount", os.readlink("/proc/self/ns/mnt")]


def isolated_client(mode, parent_mount, confirmed):
    guard(confirmed)
    current = os.readlink("/proc/self/ns/mnt")
    if current in (parent_mount, os.readlink("/proc/1/ns/mnt")):
        raise ValueError("Private mount namespace not established")
    # These mounts exist only inside this helper's private namespace.
    run("/usr/bin/mount", "-t", "tmpfs", "-o", "size=1m,mode=0755,nosuid,nodev,noexec", "tmpfs", "/run")
    run("/usr/bin/mount", "-t", "tmpfs", "-o", "size=1m,mode=0755,nosuid,noexec", "tmpfs", "/dev")
    for name, major, minor in (("null", 1, 3), ("random", 1, 8), ("urandom", 1, 9)):
        path = "/dev/" + name
        os.mknod(path, stat.S_IFCHR | 0o666, os.makedev(major, minor))
        os.chmod(path, 0o666)
    account = pwd.getpwnam("nobody")
    if account.pw_uid <= 0 or account.pw_gid <= 0 or mode not in LIFETIMES:
        raise ValueError("Unexpected client identity or mode")
    command = ["/usr/bin/setpriv", "--reuid", str(account.pw_uid), "--regid", str(account.pw_gid),
               "--clear-groups", "--no-new-privs", "--bounding-set=-all", "--inh-caps=-all",
               "--ambient-caps=-all", "/usr/bin/python3", "-B",
               str(CODE / "awtserver_agent_service_worker.py"), "_child", mode]
    os.execve(command[0], command, ENV)


def remove_owned(cid, token):
    owned(cid, token)
    docker("rm", "-f", cid)
    if cid in matching_ids() or matching_ids():
        raise ValueError("Container removal not verified")
    raw = docker("ps", "-a", "--no-trunc", "--filter", f"id={cid}", "--format", "{{.ID}}")
    if raw.strip():
        raise ValueError("Exact container still present")
    print("VM runtime container removal verified", file=sys.stderr)


@contextmanager
def maintenance_context(confirmed):
    """Join the preview window whenever its VM state is provisioned.

    Legacy inference-only guests have no preview state or cleanup capability.
    Enrollment must occur with all mutation owners quiesced; a missing state
    directory is not evidence of exclusion or permission to execute cleanup.
    An existing but unusable directory, including a broken symlink, is not
    an opt-out. Never fall back after a failed coordinated reservation.
    """
    try:
        inventory.STATE.lstat()
    except FileNotFoundError:
        yield
        return
    with maintenance.window("inference_runtime", confirmed=confirmed):
        yield


def investigate(mode, evidence, confirmed, *, offline_import=False):
    guard(confirmed)
    evidence = broker.eligible_evidence(evidence)
    if mode not in LIFETIMES:
        raise ValueError("Unknown model mode")
    with runtime_lock():
        if not worker.available_ram():
            return {"status": "not_started"}
        with maintenance_context(confirmed):
            model_directory()
            if docker("info", "--format", "{{.CgroupVersion}}").strip() != b"2":
                raise ValueError("Requires Docker cgroup v2")
            image_id = staged_image() if offline_import else local_image()
            image_ref = STAGED_IMAGE_ID if offline_import else IMAGE
            if matching_ids():
                raise ValueError("Existing runtime container; preserve for reconciliation")
            token = uuid.uuid4().hex
            cid = docker(*container_args(mode, token, image_ref)).decode("ascii").strip()
            if not CID.fullmatch(cid):
                raise ValueError("Creation outcome uncertain")
            try:
                verify_config(owned(cid, token), image_id, mode)
                docker("start", cid)
                info = owned(cid, token)
                if info["State"]["Running"] is not True:
                    raise ValueError("Runtime not running")
                pid = info["State"]["Pid"]
                verify_cgroup(pid)
                docker("exec", cid, "sh", "-c",
                       "test ! -e /dev/dri && test ! -e /dev/kfd && test ! -e /dev/nvidiactl && test ! -S /var/run/docker.sock")
                wait_ready(cid)
                if not worker.available_ram():
                    result = {"status": "not_started"}
                else:
                    raw = run(*client_command(pid, mode), timeout=worker.DEADLINES[mode],
                              data=ledger.encode(evidence).encode("ascii"))
                    if len(raw) > ledger.MAX_RESULT:
                        raise ValueError("Oversized client result")
                    result = diag.parse(raw)
                    if type(result) is not dict:
                        raise ValueError("Invalid client result")
                    if set(result) == {"status", "result"} and result["status"] == "completed":
                        if result["result"].get("model_mode") != mode:
                            raise ValueError("Unexpected model mode")
                        ledger.result_summary(result["result"], evidence)
                    elif result not in ({"status": "uncertain"}, {"status": "not_started"}):
                        raise ValueError("Unexpected runtime status")
            finally:
                # No result leaves this owner unless exact container cleanup succeeds.
                remove_owned(cid, token)
            return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "investigate", "_client"))
    parser.add_argument("--confirm-vm", action="store_true")
    parser.add_argument("--mode", choices=tuple(LIFETIMES), default="direct")
    parser.add_argument("--parent-mount")
    parser.add_argument("--offline-import", action="store_true",
                        help="Use only the fixed audited image config ID from a verified offline archive")
    args = parser.parse_args(argv)
    if args.offline_import and args.command == "_client":
        parser.error("Offline image selection belongs to the VM owner")
    if args.command == "plan":
        print(json.dumps({"vm_only": True, "image": STAGED_IMAGE_ID if args.offline_import else IMAGE,
                          "registry_pin": IMAGE, "offline_import": args.offline_import, "model": diag.MODEL,
                          "model_directory": str(MODELS), "cpu_cores": 2, "memory_bytes": LIMIT,
                          "additional_swap_bytes": 0, "container_lifetime_seconds": LIFETIMES[args.mode],
                          "production_authorized": False}, indent=2))
        return 0
    def interrupted(signum, frame):
        raise RuntimeError("Runtime interrupted")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        guard(args.confirm_vm)
        if args.command == "_client":
            isolated_client(args.mode, args.parent_mount, args.confirm_vm)
            return 1
        raw = sys.stdin.buffer.read(diag.MAX_INPUT + 1)
        if len(raw) > diag.MAX_INPUT:
            raise ValueError("Oversized incident evidence")
        result = investigate(args.mode, diag.parse(raw), args.confirm_vm,
                             offline_import=args.offline_import)
        print(json.dumps(result, indent=2))
        return int(result["status"] == "uncertain")
    except REFUSALS:
        print("ERROR: VM runtime refused or incomplete; preserve and inspect exact container state", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
