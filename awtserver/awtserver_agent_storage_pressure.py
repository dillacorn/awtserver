"""Read-only root filesystem pressure observation, scoped to the current mount.

No OMV, Docker, model, subprocess, scheduler, ledger or repair authority.
The enrolled observer requires explicit selection; the separate advisory
observer reports the current namespace root without enrollment.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

SUPPORTED = frozenset({"ext4", "xfs"})
DEVICE = re.compile(r"(?:0|[1-9][0-9]{0,9}):(?:0|[1-9][0-9]{0,9})")
MAX_MOUNTINFO = 4 * 1024 * 1024


def bounded_read(path, limit):
    with open(path, "rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Oversized kernel mount evidence")
    return raw


def identity(fd):
    info = bounded_read("/proc/self/fdinfo/" + str(fd), 4096)
    ids = re.findall(rb"(?m)^mnt_id:[ \t]+([0-9]+)$", info)
    if len(ids) != 1:
        raise ValueError("Missing descriptor mount identity")
    matches = []
    for line in bounded_read("/proc/self/mountinfo", MAX_MOUNTINFO).splitlines():
        left, sep, right = line.partition(b" - ")
        fields = left.split()
        if not fields or fields[0] != ids[0]:
            continue
        rest = right.split()
        if not sep or len(fields) < 6 or len(rest) < 3 or fields[4] != b"/":
            raise ValueError("Unexpected root mount")
        if fields[3] != b"/":
            raise ValueError("Subtree root mount is unsupported")
        device = fields[2].decode("ascii")
        dev = os.fstat(fd).st_dev
        if device != f"{os.major(dev)}:{os.minor(dev)}":
            raise ValueError("Descriptor and mount device differ")
        opts = fields[5].split(b",")
        if (b"ro" in opts) == (b"rw" in opts):
            raise ValueError("Unexpected mount access mode")
        matches.append((int(ids[0]), device, rest[0].decode("ascii"), b"ro" in opts))
    if len(matches) != 1:
        raise ValueError("Root mount identity ambiguous or unavailable")
    return matches[0]


def thresholds(high, recovery):
    if (type(high) is not int or type(recovery) is not int
            or not 1 <= recovery < high <= 99):
        raise ValueError("Expected 1 <= recovery < high <= 99")


def counters(total, free, available, size):
    if (any(type(n) is not int for n in (total, free, available, size))
            or not 0 <= available <= free <= total or total <= 0 or size <= 0):
        raise ValueError("Invalid filesystem accounting")
    used = total - free
    denominator = used + available
    if denominator <= 0:
        raise ValueError("No usable capacity denominator")
    # Match df's ceiling of used/(used+available). Reserved blocks are
    # neither used nor available.
    percent = (100 * used + denominator - 1) // denominator
    return {"total": total * size, "used": used * size,
            "free": free * size, "available": available * size,
            "reserved": (free - available) * size, "used_percent": percent}


def classify(stats, read_only, high=85, recovery=80):
    thresholds(high, recovery)
    blocks = counters(stats.f_blocks, stats.f_bfree, stats.f_bavail, stats.f_frsize)
    inodes = counters(stats.f_files, stats.f_ffree, stats.f_favail, 1)
    pressure = []
    if blocks["used_percent"] >= high:
        pressure.append("capacity")
    if inodes["used_percent"] >= high:
        pressure.append("inodes")
    if read_only or stats.f_flag & os.ST_RDONLY:
        pressure.append("read_only")
    if pressure:
        state = "pressure"
    elif max(blocks["used_percent"], inodes["used_percent"]) <= recovery:
        state = "below_recovery_threshold"
    else:
        state = "between_thresholds"
    return {"state": state, "pressure": pressure, "bytes": blocks, "inodes": inodes}


def observe_root(device, fstype, high=85, recovery=80):
    thresholds(high, recovery)
    if (type(device) is not str or not DEVICE.fullmatch(device)
            or type(fstype) is not str or fstype not in SUPPORTED):
        raise ValueError("Expected explicitly selected ext4/xfs root device")
    return _observe_root((device, fstype), high, recovery)


def _observe_root(selection, high, recovery):
    result = {"schema": 1, "target": "root", "threshold_percent": high,
              "recovery_percent": recovery, "execution_authorized": False,
              "incident_closure_authorized": False}
    start = time.time()
    monotonic = time.monotonic()
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        fd = os.open("/", flags)
        try:
            before = identity(fd)
            if before[2] not in SUPPORTED or not DEVICE.fullmatch(before[1]):
                raise ValueError("Unsupported root filesystem")
            if selection is not None and before[1:3] != selection:
                raise ValueError("Root device differs from selection")
            stats = os.fstatvfs(fd)
            check = os.open("/", flags)
            try:
                if identity(check) != before or identity(fd) != before:
                    raise ValueError("Root identity changed during observation")
            finally:
                os.close(check)
            result.update(classify(stats, before[3], high, recovery))
        finally:
            os.close(fd)
        now = time.time()
        if now < start or time.monotonic() - monotonic > 30 or now - start > 30:
            raise ValueError("Observation time uncertain")
        result.update({"mount_id": before[0], "device": before[1], "fstype": before[2],
                       "observed_at_epoch": int(now), "identity_scope": "current_mount_namespace"})
        return result
    except (OSError, ValueError, OverflowError):
        # No raw kernel sources, paths or exception text in the report.
        return {"schema": 1, "target": "root", "state": "unavailable",
                "observed_at_epoch": int(time.time()), "execution_authorized": False,
                "incident_closure_authorized": False}


def observe_current_root():
    """Advisory capacity only; never enroll a target or expose device IDs."""
    sample = _observe_root(None, 85, 80)
    result = {"schema": 1, "source": "current_namespace_root",
              "observed_at_epoch": sample["observed_at_epoch"],
              "observation_state": "source_unavailable",
              "identity_scope": "current_mount_namespace",
              "enrolled_policy": False, "execution_authorized": False,
              "incident_closure_authorized": False}
    if sample["state"] != "unavailable":
        result.update({"observation_state": "capacity_observed",
                       "pressure_state": sample["state"],
                       "pressure": sample["pressure"], "bytes": sample["bytes"],
                       "inodes": sample["inodes"], "fstype": sample["fstype"],
                       "preview_threshold_percent": 85,
                       "preview_recovery_percent": 80})
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--expected-device", required=True, help="Current root MAJ:MIN")
    parser.add_argument("--expected-fstype", required=True, choices=sorted(SUPPORTED))
    parser.add_argument("--high", type=int, default=85)
    parser.add_argument("--recovery", type=int, default=80)
    args = parser.parse_args(argv)
    try:
        result = observe_root(args.expected_device, args.expected_fstype, args.high, args.recovery)
    except ValueError:
        print("ERROR: invalid storage observation selection", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 1 if result["state"] == "unavailable" else 2 if result["state"] == "pressure" else 0


if __name__ == "__main__":
    sys.exit(main())
