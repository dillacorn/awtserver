#!/usr/bin/env python3
"""Maintainer-only offline COW acceptance launcher, not agent runtime code.

Run a reviewed copy independently of the candidate archive. The archive
is data on the host and is executed only in a fresh networkless guest.
"""
from __future__ import annotations

import argparse
import base64
import grp
import hashlib
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import uuid

ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "HOME": "/root"}
MAX_ARCHIVE = 32 * 1024 * 1024
MAX_SERIAL = 8 * 1024 * 1024
MAX_CHILD = 1024 * 1024 * 1024
RAM = 2048
FIXTURES = {
    "notifications": ("tests/notification_timer_vm_acceptance.py",
                      "AWTSERVER_NOTIFICATION_TIMER_VM=PASS"),
    "agent": ("tests/agent_vm_acceptance.py", "AWTSERVER_AGENT_VM=PASS_EXCEPT_MAIL"),
    "recovery": ("tests/recovery_vm_acceptance.py", "AWTSERVER_RECOVERY_VM=PASS"),
    "lifecycle-history": ("tests/lifecycle_history_vm_acceptance.py", "AWTSERVER_LIFECYCLE_HISTORY_VM=PASS"),
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], env=ENV, check=True, **kwargs)


def canonical_regular(path):
    require(path.is_absolute() and path.resolve(strict=True) == path,
            "Expected canonical absolute file")
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode), "Expected regular file")
    return info


def signature(path):
    info = canonical_regular(path)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_uid, info.st_gid, info.st_mode)


def archive_bytes(path, digest):
    require(re.fullmatch(r"[0-9a-f]{64}", digest), "Expected exact archive SHA256")
    before = canonical_regular(path)
    require(0 < before.st_size <= MAX_ARCHIVE, "Invalid source archive size")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require((info.st_dev, info.st_ino, info.st_size) ==
                (before.st_dev, before.st_ino, before.st_size), "Archive changed")
        data = stream.read(MAX_ARCHIVE + 1)
        after = os.fstat(stream.fileno())
    require(len(data) == before.st_size and
            (after.st_size, after.st_mtime_ns, after.st_ctime_ns) ==
            (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            and hashlib.sha256(data).hexdigest() == digest, "Archive integrity mismatch")
    return data


def image_chain(qemu_img, identity, image):
    raw = run(*identity, qemu_img, "info", "--backing-chain", "--output=json",
              image, stdout=subprocess.PIPE, timeout=30).stdout
    require(len(raw) <= 1024 * 1024, "Oversized image chain")
    entries = json.loads(raw)
    require(type(entries) is list and 1 <= len(entries) <= 8, "Unexpected image chain")
    paths = []
    expected = image
    for index, entry in enumerate(entries):
        filename = Path(entry["filename"])
        if not filename.is_absolute():
            require(index > 0, "Relative top-level image")
            filename = paths[-1].parent / filename
        filename = filename.resolve(strict=True)
        require(filename == expected and filename not in paths, "Backing identity mismatch")
        canonical_regular(filename)
        specific = entry.get("format-specific", {}).get("data", {})
        require(entry["format"] == "qcow2" and not entry.get("encrypted")
                and not entry.get("dirty-flag") and not entry.get("corrupt")
                and not specific.get("data-file") and not specific.get("data-file-raw")
                and not specific.get("corrupt") and type(entry.get("virtual-size")) is int
                and entry["virtual-size"] > 0, "Unsupported image format")
        paths.append(filename)
        backing = entry.get("full-backing-filename") or entry.get("backing-filename")
        if backing:
            next_path = Path(backing)
            if not next_path.is_absolute():
                next_path = filename.parent / next_path
            require(next_path.resolve(strict=True) == next_path and index + 1 < len(entries),
                    "Noncanonical or incomplete backing chain")
            expected = next_path
        else:
            require(index + 1 == len(entries), "Unexpected extra backing image")
    return tuple(paths)


def seed_payload(raw, revision, fixture, identifier):
    require(re.fullmatch(r"[0-9a-f]{40}", revision), "Invalid source revision")
    require(fixture in FIXTURES, "Unregistered fixture")
    require(re.fullmatch(r"[0-9a-f]{32}", identifier), "Invalid instance identifier")
    entry, _ = FIXTURES[fixture]
    archive = f"/root/awtserver-acceptance-{identifier}.tar.gz"
    script_path = f"/root/awtserver-acceptance-{identifier}.sh"
    guest_dir = f"/root/awtserver-acceptance-{identifier}"
    digest = hashlib.sha256(raw).hexdigest()
    script = f"""#!/bin/bash
set -euo pipefail
umask 022
finish() {{
    local status="$?"
    trap - EXIT
    printf '\\nAWTSERVER_ACCEPTANCE_GUEST_STATUS=%s\\n' "$status" > /dev/ttyS0
    sync
    /usr/bin/systemctl poweroff
}}
trap finish EXIT
main() {{
    test "$(hostname)" = awtserver-agent-test
    test "$(id -u)" -eq 0
    printf '%s  %s\\n' '{digest}' '{archive}' | sha256sum -c -
    mkdir -m 0700 '{guest_dir}'
    tar --no-same-owner --no-same-permissions -xzf '{archive}' -C '{guest_dir}'
    cd '{guest_dir}/source'
    printf 'Requested source revision: %s\\n' '{revision}'
    /usr/bin/python3 -I -B '{entry}' --confirm-vm
}}
main > /dev/ttyS0 2>&1
"""
    config = {"hostname": "awtserver-agent-test", "preserve_hostname": False,
              "write_files": [
                  {"path": archive, "owner": "root:root", "permissions": "0600",
                   "encoding": "b64", "content": base64.b64encode(raw).decode("ascii")},
                  {"path": script_path, "owner": "root:root", "permissions": "0700",
                   "content": script}],
              "runcmd": [["/bin/bash", script_path]]}
    meta = {"instance-id": "awtserver-acceptance-" + identifier,
            "local-hostname": "awtserver-agent-test"}
    return "#cloud-config\n" + json.dumps(config) + "\n", json.dumps(meta) + "\n"


def result_ok(status, output, fixture):
    _, marker = FIXTURES[fixture]
    lines = [line.strip() for line in output.splitlines()]
    # Reject duplicate/contradictory status evidence, not just substrings.
    return (status == 0 and lines.count(marker) == 1
            and [line for line in lines if line.startswith("AWTSERVER_ACCEPTANCE_GUEST_STATUS=")]
            == ["AWTSERVER_ACCEPTANCE_GUEST_STATUS=0"])


def preflight(base):
    require(os.geteuid() == 0 and os.uname().nodename == "openmediavault"
            and os.uname().machine == "x86_64"
            and Path("/etc/openmediavault").is_dir(),
            "Expected previously reviewed OMV/KVM maintainer host")
    require("," not in str(base) and "\n" not in str(base), "Unsafe image path")
    canonical_regular(base)
    tools = {name: shutil.which(name, path=ENV["PATH"]) for name in
             ("qemu-img", "qemu-system-x86_64", "cloud-localds", "setpriv", "timeout", "prlimit")}
    require(all(tools.values()), "Missing existing VM tools")
    kvm = Path("/dev/kvm").stat()
    require(stat.S_ISCHR(kvm.st_mode) and kvm.st_gid == grp.getgrnam("kvm").gr_gid,
            "Unexpected KVM identity")
    user = pwd.getpwnam("nobody")
    require(user.pw_uid > 0 and user.pw_gid == grp.getgrnam("nogroup").gr_gid,
            "Unexpected QEMU identity")
    identity = (tools["setpriv"], f"--reuid={user.pw_uid}", f"--regid={user.pw_gid}",
                f"--groups={kvm.st_gid}", "--no-new-privs")
    memory = {line.split(":", 1)[0]: line.split(":", 1)[1].strip()
              for line in Path("/proc/meminfo").read_text().splitlines() if ":" in line}
    require(int(memory["MemAvailable"].split()[0]) >= (RAM + 1024) * 1024,
            "Insufficient available memory")
    require(shutil.disk_usage("/var/tmp").free >= 3 * 1024**3, "Insufficient scratch space")
    run(*identity, "/usr/bin/test", "-r", base)
    run(*identity, "/usr/bin/test", "-w", "/dev/kvm")
    return tools, identity, user, image_chain(tools["qemu-img"], identity, base)


def launch(work, tools, identity, user, chain, raw, revision, fixture):
    before = {p: signature(p) for p in chain}
    try:
        user_data, meta = seed_payload(raw, revision, fixture, uuid.uuid4().hex)
        (work / "user-data").write_text(user_data, encoding="utf-8")
        (work / "meta-data").write_text(meta, encoding="ascii")
        vm = work / "vm"
        vm.mkdir(mode=0o700)
        os.chown(vm, user.pw_uid, user.pw_gid)
        child = vm / "test.qcow2"
        seed = work / "seed.img"
        run(*identity, tools["qemu-img"], "create", "-f", "qcow2", "-F", "qcow2",
            "-b", chain[0], child, timeout=30)
        os.chown(vm, 0, user.pw_gid)
        vm.chmod(0o710)
        require(image_chain(tools["qemu-img"], identity, child) == (child, *chain),
                "Unexpected child backing chain")
        run(tools["cloud-localds"], seed, work / "user-data", work / "meta-data", timeout=60)
        canonical_regular(seed)
        os.chown(seed, 0, user.pw_gid)
        seed.chmod(0o440)
        require(before == {p: signature(p) for p in chain}, "Backing changed before boot")
        args = [tools["timeout"], "--signal=TERM", "--kill-after=15s", "900s",
                tools["prlimit"], f"--fsize={MAX_CHILD}:{MAX_CHILD}", "--", *identity,
                tools["qemu-system-x86_64"], "-machine", "accel=kvm", "-cpu", "host",
                "-smp", "2", "-m", str(RAM),
                "-drive", f"file={child},format=qcow2,if=virtio",
                "-drive", f"file={seed},format=raw,if=virtio,readonly=on",
                "-nic", "none", "-display", "none", "-monitor", "none", "-serial", "stdio",
                "-no-reboot"]
        serial = work / "serial.log"
        with serial.open("xb") as log, subprocess.Popen(
                args, env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, start_new_session=True) as proc:
            try:
                while True:
                    line = proc.stdout.readline(65536)
                    if not line:
                        break
                    require(log.tell() + len(line) <= MAX_SERIAL, "Serial evidence limit")
                    log.write(line)
                    log.flush()
                    message = line.decode(errors="replace").strip()
                    if any(marker in message for marker in ("PASS:", "AWTSERVER_", "ERROR:", "Traceback")):
                        print(message, flush=True)
                status = proc.wait()
            except BaseException:
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        proc.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                raise
        output = serial.read_text(encoding="utf-8", errors="replace")
        print(f"QEMU status: {status}", flush=True)
        if not result_ok(status, output, fixture):
            print("\n".join(output.splitlines()[-80:]), flush=True)
            raise ValueError("Guest acceptance failed or completion evidence missing")
    finally:
        require(before == {p: signature(p) for p in chain}, "Backing-image metadata changed")
        print("Original backing-image metadata unchanged (not full content hash).", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--fixture", choices=sorted(FIXTURES), required=True)
    parser.add_argument("--confirm-disposable", action="store_true", required=True)
    args = parser.parse_args(argv)
    work = None
    try:
        os.umask(0o077)
        require(re.fullmatch(r"[0-9a-f]{40}", args.revision), "Invalid revision")
        tools, identity, user, chain = preflight(args.base)
        raw = archive_bytes(args.archive, args.sha256)
        work = Path(tempfile.mkdtemp(prefix="awtserver-acceptance-vm.", dir="/var/tmp"))
        os.chown(work, 0, user.pw_gid)
        work.chmod(0o710)
        print(f"Requested revision: {args.revision}; archive SHA256: {args.sha256}", flush=True)
        print(f"Evidence: {work}", flush=True)
        launch(work, tools, identity, user, chain, raw, args.revision, args.fixture)
        print("AWTSERVER_VM_ACCEPTANCE=PASS", flush=True)
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr, flush=True)
        return 1
    finally:
        if work is not None:
            print(f"Evidence retained: {work}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
