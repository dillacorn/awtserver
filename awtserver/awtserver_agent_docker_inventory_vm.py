"""Operator-only VM Docker inventory and sampled preview history.

Fixed read-only Docker commands. No remote interface, mutation, approval or
production deployment. The preview does not prove continuous disuse.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import platform
import re
import selectors
import stat
import subprocess
import sys
import time

CODE = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(CODE))
from awtserver import apply_guard
import awtserver_agent_pilot as pilot
import awtserver_agent_docker_preview as rules
import awtserver_agent_storage_pressure as pressure

STATE = Path("/var/lib/awtserver-docker-preview-vm")
SOCKET = Path("/run/docker.sock")
ROOT = Path("/var/lib/docker")
PINNED = "sha256:3b49fee2c2c39e1e57d90927cbf5eab16f5e9682ee45c6f5181887854c9fdc49"
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/nonexistent"}
DOCKER = ("/usr/bin/docker", "--host", "unix:///run/docker.sock")
MAX_OUTPUT = 1024 * 1024
REFUSALS = (OSError, ValueError, TypeError, KeyError, OverflowError,
            RecursionError, subprocess.SubprocessError)


def guard(confirmed):
    apply_guard(confirmed)
    if platform.node() != "awtserver-agent-test" or platform.machine() != "x86_64":
        raise ValueError("Expected designated disposable VM")
    for name in ("awtserver.py", "awtserver_agent_pilot.py",
                 "awtserver_agent_storage_pressure.py", "awtserver_agent_docker_preview.py",
                 "awtserver_agent_docker_inventory_vm.py"):
        pilot.trusted_bytes(CODE / name)
    pilot.trusted_directory(STATE)
    if stat.S_IMODE(STATE.stat().st_mode) != 0o700:
        raise ValueError("Expected preprovisioned private root state")
    config = STATE / "docker-config"
    pilot.trusted_directory(config)
    if stat.S_IMODE(config.stat().st_mode) != 0o700 or any(config.iterdir()):
        raise ValueError("Expected empty private Docker CLI config")


def parse(raw):
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError("Duplicate JSON key")
            value[key] = item
        return value
    return json.loads(raw, object_pairs_hook=unique)


def docker(*args, deadline, config=None):
    # Fixed internal argument builders only, no shell, ambient Docker context,
    # credential helper, stdin or raw stderr. Bound pipe bytes and wall time.
    remaining = min(10, deadline - time.monotonic())
    if remaining <= 0:
        raise ValueError("Inventory deadline")
    end = time.monotonic() + remaining
    command = [*DOCKER, "--config", str(STATE / "docker-config" if config is None else config), *args]
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, env=ENV) as proc:
        try:
            result = bytearray()
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    left = end - time.monotonic()
                    if left <= 0 or not selector.select(left):
                        raise ValueError("Docker query deadline")
                    data = os.read(proc.stdout.fileno(), 65536)
                    if not data:
                        break
                    result.extend(data)
                    if len(result) > MAX_OUTPUT:
                        raise ValueError("Docker query output limit")
            if proc.wait(timeout=max(0.001, end-time.monotonic())) != 0:
                raise ValueError("Docker query failed")
            return bytes(result)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


def mount_scope():
    pilot.trusted_directory(ROOT)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    root = os.open("/", flags)
    try:
        data = os.open(ROOT, flags)
        try:
            ident = pressure.identity(root)
            info = pressure.bounded_read("/proc/self/fdinfo/" + str(data), 4096)
            ids = re.findall(rb"(?m)^mnt_id:[ \t]+([0-9]+)$", info)
            if (ident[2] not in pressure.SUPPORTED or ident[3]
                    or ids != [str(ident[0]).encode("ascii")]
                    or os.fstat(root).st_dev != os.fstat(data).st_dev
                    or os.fstatvfs(data).f_flag & os.ST_RDONLY):
                raise ValueError("Docker storage must be on the selected writable root mount")
            return [*ident, os.fstat(data).st_ino]
        finally:
            os.close(data)
    finally:
        os.close(root)


def scope(deadline):
    pilot.trusted_directory(SOCKET.parent)
    info = SOCKET.lstat()
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o007 or SOCKET.resolve(strict=True) != SOCKET):
        raise ValueError("Unexpected local Docker socket")
    before = mount_scope()
    fields = parse(docker("info", "--format",
        '[{{json .ID}},{{json .DockerRootDir}},{{json .Driver}},{{json .Swarm.LocalNodeState}},{{json .SecurityOptions}}]',
        deadline=deadline))
    if (type(fields) is not list or len(fields) != 5
            or type(fields[0]) is not str or not re.fullmatch(r"[A-Za-z0-9:-]{1,128}", fields[0])
            or fields[1:4] != [str(ROOT), "overlay2", "inactive"]
            or type(fields[4]) is not list or not fields[4]
            or any(type(x) is not str or "rootless" in x or "userns" in x for x in fields[4])):
        raise ValueError("Unsupported Docker daemon configuration")
    after = SOCKET.lstat()
    if (info.st_dev, info.st_ino, info.st_ctime_ns) != (after.st_dev, after.st_ino, after.st_ctime_ns) or mount_scope() != before:
        raise ValueError("Docker endpoint changed")
    boot = pressure.bounded_read("/proc/sys/kernel/random/boot_id", 128).decode("ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot):
        raise ValueError("Invalid boot identity")
    return rules.digest([boot, os.readlink("/proc/self/ns/mnt"), before,
                         info.st_dev, info.st_ino, info.st_ctime_ns, fields])


def listed(raw, pattern):
    values = raw.decode("ascii").splitlines()
    if len(values) > 4 * rules.MAX_OBJECTS:
        raise ValueError("Inventory list limit")
    return sorted(rules.ids(sorted(set(values)), pattern))


def inspect_rows(kind, selected, fmt, deadline, *, config=None):
    result = []
    for i in range(0, len(selected), 64):
        batch = selected[i:i+64]
        kwargs = {} if config is None else {"config": config}
        rows = docker(kind, "inspect", "--format", fmt, *batch, deadline=deadline, **kwargs).splitlines()
        if len(rows) != len(batch):
            raise ValueError("Incomplete inspect batch")
        result.extend(parse(row) for row in rows)
    return result


def references(value):
    if value is None:
        return False
    if (type(value) is not list or len(value) > rules.MAX_OBJECTS
            or any(type(x) is not str or not x or len(x) > 1024 for x in value)):
        raise ValueError("Invalid image references")
    return bool(value)


def sample(deadline):
    images = listed(docker("image", "ls", "--all", "--quiet", "--no-trunc", deadline=deadline), rules.IMAGE)
    dangling = listed(docker("image", "ls", "--all", "--quiet", "--no-trunc",
                             "--filter", "dangling=true", deadline=deadline), rules.IMAGE)
    containers = listed(docker("container", "ls", "--all", "--quiet", "--no-trunc", deadline=deadline), rules.HEX)
    rows = inspect_rows("image", images,
        '[{{json .Id}},{{json .RepoTags}},{{json .RepoDigests}},{{json .Parent}}]', deadline)
    image_rows = []
    for row in rows:
        if type(row) is not list or len(row) != 4 or type(row[3]) is not str:
            raise ValueError("Invalid image inspection")
        image_rows.append(dict(id=rules.identifier(row[0]), tagged=references(row[1]),
                               has_digest=references(row[2]), parent=row[3] or None))
    rows = inspect_rows("container", containers, '[{{json .Id}},{{json .Image}}]', deadline)
    container_rows = []
    for row in rows:
        if type(row) is not list or len(row) != 2:
            raise ValueError("Invalid container inspection")
        container_rows.append(dict(id=rules.identifier(row[0], rules.HEX),
                                   image=rules.identifier(row[1])))
    if sorted(r["id"] for r in image_rows) != images or sorted(r["id"] for r in container_rows) != containers:
        raise ValueError("Inspection identity mismatch")
    return dict(images=sorted(image_rows,key=lambda r:r["id"]), dangling=dangling,
                containers=sorted(container_rows,key=lambda r:r["id"]))


def collect(policy):
    _, protected = rules.policy_key(policy)
    start = time.time()
    deadline = time.monotonic() + 30
    before = scope(deadline)
    if before != policy["scope"]:
        raise ValueError("Foreign daemon/filesystem scope")
    first = sample(deadline)
    if sample(deadline) != first or scope(deadline) != before:
        raise ValueError("Inventory changed during collection")
    if PINNED in {r["id"] for r in first["images"]} and PINNED not in protected:
        raise ValueError("Known model image not explicitly protected")
    now = time.time()
    if now < start or now-start > 30 or time.monotonic() > deadline:
        raise ValueError("Inventory time uncertain")
    # Completeness is limited to two matching local CLI samples and the
    # operator-declared fixture protection lists, not continuous event history.
    snapshot = dict(scope=before, observed_at=int(now), complete=True,
                    protection_complete=True, **first)
    rules.inventory(snapshot)
    return snapshot


def private_json(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError("Unsafe preview state")
    return parse(pilot.trusted_bytes(path))


@contextmanager
def lock():
    fd = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def save(fd, value):
    payload = (json.dumps(value, sort_keys=True, separators=(",", ":"))+"\n").encode("ascii")
    if len(payload) > MAX_OUTPUT:
        raise ValueError("Preview state limit")
    temp = STATE / "history.new"
    out = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(out,"wb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, STATE / "history.json")
    os.fsync(fd)


MAINTENANCE_ACTORS = frozenset({"watchtower", "compose", "image_pull",
                                "image_build", "backup", "inference_runtime"})


def require_idle_maintenance():
    if os.path.lexists(STATE / "maintenance.new"):
        raise ValueError("Interrupted maintenance record write")
    path = STATE / "maintenance.json"
    if not os.path.lexists(path):
        return None
    value = private_json(path)
    rules.exact(value, ("schema", "state", "actor", "window_id", "scope",
                        "started_at", "finished_at"))
    if (type(value["schema"]) is not int or value["schema"] != 1
            or value["state"] != "completed"
            or type(value["actor"]) is not str
            or value["actor"] not in MAINTENANCE_ACTORS
            or type(value["window_id"]) is not str
            or not re.fullmatch(r"[0-9a-f]{32}", value["window_id"])):
        raise ValueError("Uncertain maintenance window; preserve evidence")
    rules.identifier(value["scope"], rules.HEX)
    start = rules.integer(value["started_at"], 1, 2**63 - 1)
    rules.integer(value["finished_at"], start, int(time.time()))
    return value


def load_history(policy, key):
    path = STATE / "history.json"
    previous = None
    if os.path.lexists(STATE / "history.new"):
        raise ValueError("Interrupted state write; preserve evidence")
    if os.path.lexists(path):
        value = private_json(path)
        rules.exact(value, ("schema","state","history"))
        if type(value["schema"]) is not int or value["schema"] != 1 or value["state"] not in ("valid","invalidated"):
            raise ValueError("Uncertain previous collection; preserve evidence")
        if value["state"] == "valid":
            previous = value["history"]
            if type(previous) is not dict:
                raise ValueError("Invalid retained history")
            rules.previous_history(previous,key,int(time.time()),policy["max_gap_seconds"])
        elif value["history"] is not None:
            raise ValueError("Invalidated state contains history")
    return previous


def poll():
    with lock() as fd:
        require_idle_maintenance()
        policy = private_json(STATE / "policy.json")
        key, _ = rules.policy_key(policy)
        previous = load_history(policy, key)
        # Persist uncertainty before the first Docker call. If killed or unable
        # to commit the replacement, no subsequent poll may reuse old age.
        save(fd,dict(schema=1,state="pending",history=previous))
        try:
            snapshot = collect(policy)
            result = rules.preview(policy,snapshot,previous,now=int(time.time()))
        except REFUSALS:
            save(fd,dict(schema=1,state="invalidated",history=None))
            raise
        history = result["history"]
        save(fd,dict(schema=1,state="valid" if history is not None else "invalidated",history=history))
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command",choices=("scope","preview"))
    parser.add_argument("--confirm-vm",action="store_true",required=True)
    args = parser.parse_args(argv)
    try:
        guard(args.confirm_vm)
        if args.command == "scope":
            result = dict(scope=scope(time.monotonic()+30),execution_authorized=False)
        else:
            result = poll()
        print(json.dumps(result,indent=2))
        return int(result.get("status")=="review_required")
    except REFUSALS:
        print("ERROR: VM Docker preview refused; no execution authorized",file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
