"""Native binary acceptance only inside the private disposable CI container.

All data/content/parity/config files are newly generated test fixtures.
Do not run the VM producer CLI here, bypass apply_guard or use host disks.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "awtserver"))
import awtserver_agent_status_producer as producer
import awtserver_agent_native_status as native


def check_isolation():
    assert os.geteuid() == 0
    assert Path("/.dockerenv").is_file()
    for forbidden in ("/var/run/docker.sock", "/run/containerd/containerd.sock",
                      "/etc/gitea-runner", "/etc/openmediavault"):
        assert not Path(forbidden).exists(), forbidden
    assert Path("/var/lib").stat().st_dev == Path("/").stat().st_dev
    assert Path("/dev/shm").stat().st_dev != Path("/").stat().st_dev
    assert Path("/usr/bin/snapraid").is_file()
    assert not Path("/etc/snapraid.conf").exists() or not Path("/etc/snapraid.conf").is_symlink()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_test():
    check_isolation()
    # Distinct temporary filesystems; no device/UUID or lock bypass switches.
    with tempfile.TemporaryDirectory(prefix="awtserver-native-ci-", dir="/var/lib") as a, \
            tempfile.TemporaryDirectory(prefix="awtserver-native-ci-", dir="/dev/shm") as b:
        work, parity_dir = Path(a), Path(b)
        work.chmod(0o755)
        data = work / "data"
        data.mkdir(mode=0o700)
        sample = data / "fixture.bin"
        sample.write_bytes(bytes(range(256)) * 2048)
        content = work / "fixture.content"
        second = parity_dir / "fixture.content"
        parity = parity_dir / "fixture.parity"
        config = work / "fixture.conf"
        config.write_text(
            f"parity {parity}\ncontent {content}\ncontent {second}\ndata fixture {data}/\n",
            encoding="ascii")
        config.chmod(0o600)
        # The only sync here creates disposable fixture parity, with all paths
        # freshly created inside the CI container and no force flags.
        command = ["/usr/bin/snapraid", "-c", str(config)]
        result = subprocess.run([*command, "sync"], capture_output=True,
                                env=producer.ENV, timeout=60)
        if result.returncode != 0:
            raise AssertionError("Synthetic sync failed: " +
                                 result.stdout[-4000:].decode(errors="replace") +
                                 result.stderr[-4000:].decode(errors="replace"))
        # SnapRAID status encodes newly synced blocks using a low timestamp
        # bit. Immediate status can report a future scrub date in the same
        # second. Allow the newly generated fixture timestamps to settle;
        # never suppress warnings or retry an unhealthy status result.
        sync_finished = int(time.time())
        time.sleep(2.1)
        assert int(time.time()) >= sync_finished + 2, "Fixture clock did not advance"
        protected = (sample, content, second, parity, config)
        before = {p: digest(p) for p in protected}
        private = work / "private"
        private.mkdir(mode=0o700)
        destination = work / "snapraid.json"

        def capture():
            # Test-only path substitution. No modification of the fixed
            # production config, no invocation of or bypass of collect().
            with patch.object(producer, "CONFIG", config), \
                    tempfile.TemporaryFile(dir=private) as output:
                return producer.capture_status(output)

        result = capture()
        summary = native.summarize_capture(result)
        assert result["status_exit"] == 0, result["status_output"]
        assert native.project_snapshot(summary, now=int(time.time()))["observation_state"] == \
            "status_reported_only", result["status_output"]
        producer.publish_snapshot(summary, destination)
        assert native.read_snapshot(destination) == summary
        assert before == {p: digest(p) for p in protected}
        # Both Linux advisory lock families are held on the fixture lock file
        # to cover the installed binary's lock mechanism without assumptions.
        lock = Path(str(content) + ".lock")
        with lock.open("a+b") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            blocked = capture()
            assert blocked["status_exit"] != 0, blocked["status_output"]
            assert "already in use" in blocked["status_output"].lower(), blocked["status_output"]
            rejected = native.summarize_capture(blocked)
            assert native.project_snapshot(rejected, now=int(time.time()))["observation_state"] == \
                "review_required"
            producer.publish_snapshot(rejected, destination)
            assert native.read_snapshot(destination) == rejected
        recovered = capture()
        assert recovered["status_exit"] == 0, recovered["status_output"]
        summary = native.summarize_capture(recovered)
        assert native.project_snapshot(summary, now=int(time.time()))["observation_state"] == \
            "status_reported_only"
        producer.publish_snapshot(summary, destination)
        assert before == {p: digest(p) for p in protected}
        # Reader runs unprivileged; the raw private capture directory stays
        # inaccessible. Use fixed, generated fixture path only in this test.
        script = (
            "import sys,os,json; from pathlib import Path;"
            "sys.path.insert(0,sys.argv[1]);"
            "import awtserver_agent_native_status as n;"
            "assert os.geteuid()!=0;"
            "p=Path(sys.argv[2]);"
            "assert not os.access(p.parent/'private',os.R_OK|os.X_OK);"
            "assert not os.access(p,os.W_OK);"
            "print(json.dumps(n.read_snapshot(p),sort_keys=True))"
        )
        # Repository checkout may be root-private. Copy only the two reader
        # source modules into the fixture's readable root-owned directory.
        modules = work / "modules"
        modules.mkdir(mode=0o755)
        for name in ("awtserver_agent_native_status.py", "awtserver_agent_incidents.py"):
            target = modules / name
            target.write_bytes((ROOT / "awtserver" / name).read_bytes())
            target.chmod(0o644)
        reader = subprocess.run(["/usr/sbin/runuser", "-u", "nobody", "--",
                                 "/usr/bin/env", "-i", "PATH=/usr/bin:/bin",
                                 "/usr/bin/python3", "-I", "-B", "-c", script,
                                 str(modules), str(destination)],
                                capture_output=True, text=True, timeout=10)
        assert reader.returncode == 0, reader.stderr
        assert json.loads(reader.stdout) == summary
        print("PASS: real synthetic SnapRAID status, contention refusal, post-lock status, "
              "unchanged fixture hashes, atomic publication and unprivileged snapshot read")


if __name__ == "__main__":
    run_test()
