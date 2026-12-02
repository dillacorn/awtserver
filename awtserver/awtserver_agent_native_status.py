"""Offline native status summarization and fixed-path sanitized snapshot reader.

No subprocess, scheduler, privilege escalation, array access or snapshot writes.
The producer is a separately authorized operator, not an MCP caller.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

from awtserver_agent_incidents import MAX_OUTPUT, _unique_pairs, _snapshot_signature

SNAPSHOT = Path("/var/lib/awtserver-status/snapraid.json")
MAX_SNAPSHOT = 4096
MAX_AGE = 900
MAX_EPOCH = 253402300799
CAPTURE_KEYS = {"captured_at_epoch", "status_exit", "capture_complete", "status_output"}
SNAPSHOT_KEYS = {"schema_version", "captured_at_epoch", "status_exit", "capture_complete",
                 "sync_state", "error_state", "warning_present", "unscrubbed_percent",
                 "zero_subsecond_files"}


def integer(value, low, high):
    return type(value) is int and low <= value <= high


def validate_snapshot(value):
    if type(value) is not dict or set(value) != SNAPSHOT_KEYS:
        raise ValueError("Unsupported snapshot schema")
    if not integer(value["schema_version"], 1, 1):
        raise ValueError("Unsupported snapshot version")
    if not integer(value["captured_at_epoch"], 0, MAX_EPOCH):
        raise ValueError("Invalid capture time")
    if not integer(value["status_exit"], -255, 255):
        raise ValueError("Invalid status exit")
    for key in ("capture_complete", "warning_present"):
        if type(value[key]) is not bool:
            raise ValueError("Invalid snapshot flag")
    if value["sync_state"] not in ("no_sync_in_progress_reported", "incomplete_reported", "unknown"):
        raise ValueError("Invalid sync state")
    if value["error_state"] not in ("no_error_detected_reported", "errors_reported", "unknown"):
        raise ValueError("Invalid error state")
    for key, limit in (("unscrubbed_percent", 100), ("zero_subsecond_files", 2**63 - 1)):
        if value[key] is not None and not integer(value[key], 0, limit):
            raise ValueError("Invalid status count")
    return dict(value)


def summarize_capture(value):
    if type(value) is not dict or set(value) != CAPTURE_KEYS:
        raise ValueError("Unsupported capture schema")
    raw = value["status_output"]
    if type(raw) is not str or len(raw.encode("utf-8")) > MAX_OUTPUT:
        raise ValueError("Invalid or oversized status output")
    if type(value["capture_complete"]) is not bool:
        raise ValueError("Invalid capture completeness")
    lines = [line.strip() for line in raw.splitlines()]
    # Exact known markers from native status output; never export arbitrary text.
    # A missing/contradictory marker is unknown. Incomplete/error markers dominate.
    incomplete = any(line == "WARNING! The array is NOT fully synced." or
                     re.fullmatch(r"You have a sync in progress at (?:100|[0-9]{1,2})%\.", line)
                     for line in lines)
    clean_sync = "No sync is in progress." in lines
    errors = any(re.fullmatch(r"(?:[1-9][0-9]*) (?:file|I/O|data) errors?\.?", line, re.I)
                 or line.startswith(("ERROR!", "msg:error:")) for line in lines)
    clean_errors = "No error detected." in lines
    complete = value["capture_complete"] and raw.endswith("\n") and "SnapRAID status report:" in lines

    def count(pattern, limit):
        matches = [int(m.group(1)) for line in lines if (m := re.fullmatch(pattern, line))]
        return matches[0] if len(matches) == 1 and matches[0] <= limit else None

    return validate_snapshot({
        "schema_version": 1, "captured_at_epoch": value["captured_at_epoch"],
        "status_exit": value["status_exit"], "capture_complete": complete,
        "sync_state": "incomplete_reported" if incomplete else (
            "no_sync_in_progress_reported" if clean_sync and complete else "unknown"),
        "error_state": "errors_reported" if errors else (
            "no_error_detected_reported" if clean_errors and complete else "unknown"),
        "warning_present": any(line.startswith(("WARNING!", "ERROR!", "msg:error:")) for line in lines),
        "unscrubbed_percent": count(r"([0-9]{1,3})% of the array is not scrubbed\.", 100),
        "zero_subsecond_files": count(r"You have ([0-9]{1,19}) files? with a zero sub-second timestamp\.", 2**63 - 1),
    })


def read_snapshot(path=SNAPSHOT, *, expected_uid=0):
    """Test-injectable path/owner, never exposed through the remote interface."""
    return validate_snapshot(read_snapshot_data(path, expected_uid=expected_uid, limit=MAX_SNAPSHOT))


def read_snapshot_data(path, *, expected_uid=0, limit=MAX_SNAPSHOT):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Noncanonical snapshot path")
    # Open each directory without following links; check ownership all the way
    # from the filesystem root. Hold the parent fd throughout the bounded read.
    directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[1:-1]:
            info = os.fstat(directory)
            if info.st_uid != expected_uid or info.st_mode & 0o022:
                raise ValueError("Untrusted snapshot directory")
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        info = os.fstat(directory)
        if info.st_uid != expected_uid or info.st_mode & 0o022:
            raise ValueError("Untrusted snapshot parent")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            before = os.fstat(fd)
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != expected_uid
                    or before.st_mode & 0o022 or before.st_nlink != 1
                    or not 0 < before.st_size <= limit):
                raise ValueError("Untrusted snapshot file")
            raw = os.read(fd, limit + 1)
            if (len(raw) != before.st_size or
                    _snapshot_signature(before) != _snapshot_signature(os.fstat(fd)) or
                    _snapshot_signature(before) != _snapshot_signature(path.lstat())):
                raise ValueError("Snapshot changed during read")
        finally:
            os.close(fd)
    finally:
        os.close(directory)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)


def project_snapshot(value, *, now):
    snapshot = validate_snapshot(value)
    age = now - snapshot["captured_at_epoch"]
    if age < 0:
        raise ValueError("Capture time is in future")
    if age > MAX_AGE:
        state = "stale"
    elif (snapshot["status_exit"] != 0 or snapshot["warning_present"]
          or snapshot["sync_state"] == "incomplete_reported"
          or snapshot["error_state"] == "errors_reported"):
        state = "review_required"
    elif (not snapshot["capture_complete"] or
          snapshot["sync_state"] == "unknown" or snapshot["error_state"] == "unknown"):
        state = "inconclusive"
    else:
        state = "status_reported_only"
    return {**snapshot, "snapshot_age_seconds": age, "observation_state": state}


def observe_status():
    now = int(time.time())
    result = {"source": "native_status_snapshot", "observed_at_epoch": now,
              "native_exit_verified": False, "live_state_verified": False,
              "mount_identity_verified": False, "execution_authorized": False,
              "incident_closure_authorized": False, "historical_ledger_consulted": False}
    try:
        result.update(project_snapshot(read_snapshot(), now=now))
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        result["observation_state"] = "source_unavailable"
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("summarize-capture",))
    parser.parse_args(argv)
    try:
        # JSON may escape characters; allow bounded encoding overhead only.
        limit = MAX_OUTPUT * 6 + 4096
        raw = sys.stdin.buffer.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Oversized capture")
        result = summarize_capture(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs))
        print(json.dumps(result, sort_keys=True))
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        print("ERROR: Native status capture refused", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
