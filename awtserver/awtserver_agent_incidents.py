"""SnapRAID evidence classification, bounded AIO log observation and private ledger.

No SnapRAID execution, repairs, notifications, inference or schedule changes.
Native run captures require operator review and never grant authorization.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time

AIO_LOG = Path("/var/log/snapraid.log")
MAX_INPUT = 256 * 1024
MAX_OUTPUT = 96 * 1024
MAX_STATUS_DELAY = 300
DB_NAME = "agent-observations.sqlite3"
APP_ID = 0x41575441
DB_VERSION = 1
# Outside TOKEN, so offline native capture targets cannot collide.
AIO_TARGET = "@aio-log"
MAX_DB_BYTES = 16 * 1024 * 1024
KEYS = {"run_id", "target", "finished_at", "status_at", "sync_exit",
        "status_exit", "sync_output", "status_output", "capture_complete",
        "mounts_verified"}
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
ERROR_COUNT = re.compile(r"^\s*(\d+)\s+(?:file|I/O|data) errors?\s*\.?\s*$",
                         re.IGNORECASE)


def _integer(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def _timestamp(value):
    return _integer(value, 0, 253402300799)


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def validate_run(value: dict) -> None:
    if not isinstance(value, dict) or set(value) != KEYS:
        raise ValueError("Unrecognized run capture schema")
    for name in ("run_id", "target"):
        if not isinstance(value[name], str) or not TOKEN.fullmatch(value[name]):
            raise ValueError("Invalid run or target identifier")
    if not _timestamp(value["finished_at"]) or not _timestamp(value["status_at"]):
        raise ValueError("Invalid capture timestamps")
    for name in ("sync_exit", "status_exit"):
        if not _integer(value[name], -255, 255):
            raise ValueError("Invalid command exit status")
    for name in ("sync_output", "status_output"):
        if not isinstance(value[name], str) or len(value[name].encode("utf-8")) > MAX_OUTPUT:
            raise ValueError("Invalid or oversized output")
    if type(value["capture_complete"]) is not bool:
        raise ValueError("Invalid capture completeness")
    if value["mounts_verified"] is not None and type(value["mounts_verified"]) is not bool:
        raise ValueError("Invalid mount verification state")


def read_run(stream) -> dict:
    raw = stream.read(MAX_INPUT + 1)
    if len(raw) > MAX_INPUT:
        raise ValueError("Capture exceeds input limit")
    value = json.loads(raw, object_pairs_hook=_unique_pairs)
    validate_run(value)
    return value


def classify_run(value: dict) -> dict:
    validate_run(value)
    # Never publish log lines, paths or model-supplied prose in a summary.
    sync = {line.strip() for line in value["sync_output"].splitlines()}
    status = {line.strip() for line in value["status_output"].splitlines()}
    lines = sync | status
    unexpected = any(
        line.startswith(("WARNING! Unexpected data modification of a file without parity!",
                         "msg:error: WARNING! Unexpected data modification of a file without parity!"))
        for line in sync)
    nonzero_errors = any(int(match.group(1)) > 0 for line in lines
                         if (match := ERROR_COUNT.fullmatch(line)))
    warnings = any(line.startswith(("WARNING!", "ERROR!", "msg:error:"))
                   for line in lines)
    flags = []
    if unexpected:
        flags.append("unexpected_file_change")
    if value["sync_exit"] != 0:
        flags.append("sync_failed")
    if nonzero_errors:
        flags.append("reported_errors")
    if value["mounts_verified"] is not True:
        flags.append("mount_identity_unverified")
    if value["status_exit"] != 0:
        flags.append("status_failed")
    if not value["capture_complete"]:
        flags.append("capture_incomplete")
    if not 0 <= value["status_at"] - value["finished_at"] <= MAX_STATUS_DELAY:
        flags.append("status_not_contemporaneous")
    if not sync.intersection({"Everything OK", "Nothing to do"}):
        flags.append("missing_sync_success_marker")
    if "No sync is in progress." not in status:
        flags.append("sync_completion_unverified")
    if "No error detected." not in status:
        flags.append("status_errors_unverified")
    if warnings:
        flags.append("warning_or_error_requires_review")

    return {
        "run_id": value["run_id"], "target": value["target"],
        "finished_at": value["finished_at"], "status_at": value["status_at"],
        "sync_exit": value["sync_exit"], "status_exit": value["status_exit"],
        "state": "review_required" if flags else "sync_verified_at_capture",
        "findings": flags,
        "execution_authorized": False,
        "live_state_verified": False,
    }


# Exact AIO v3.4 messages observed in reviewed host evidence. These are
# reported events, not native exit status or proof of protection.
AIO_LINE = re.compile(
    r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] "
    r"snapraid-aio-script\.sh: (INFO|WARN|ERROR): '(.*)'$"
)
AIO_EVENTS = {
    ("INFO", "Previous sync completed successfully, proceeding."): "prior_sync_check_passed",
    ("INFO", "SnapRAID SYNC Job started"): "sync_started",
    ("INFO", "SnapRAID SYNC Job finished"): "sync_finished_unverified",
    ("INFO", "SnapRAID SCRUB Job started"): "scrub_started_unverified",
    ("INFO", "SnapRAID SCRUB Job(s) finished"): "scrub_finished_unverified",
    ("WARN", "Check output of SYNC job. Could not detect marker. Not running SCRUB job."):
        "sync_marker_missing",
    ("WARN", "The array is NOT fully synced. Stopping the script."):
        "prior_sync_blocked",
    ("WARN", "[WARNING] - Previous SnapRAID sync did not complete correctly."):
        "prior_sync_blocked",
}
AIO_COMPLETED = re.compile(
    r"\[COMPLETED\] DIFF \+ SYNC \+ SCRUB Jobs "
    r"\(SnapRAID on [A-Za-z0-9_.-]{1,253}\)"
)
AIO_FAILED = re.compile(
    r"\[SEVERE WARNING\] SYNC job ran but did not complete successfully "
    r"\(SnapRAID on [A-Za-z0-9_.-]{1,253}\)"
)
AIO_FAILURES = {"sync_marker_missing", "sync_failure_reported", "prior_sync_blocked"}


def inspect_aio_log(raw: bytes) -> dict:
    """Summarize a bounded, reviewed AIO log excerpt in physical line order.

    Local wall-clock strings are not schedule timestamps. No run identity,
    native exit status, completeness or source provenance is inferred.
    """
    if not isinstance(raw, bytes) or len(raw) > MAX_INPUT:
        raise ValueError("Invalid or oversized AIO log excerpt")
    text = raw.decode("utf-8", errors="strict")
    partial_tail = bool(text) and not text.endswith("\n")
    lines = text.split("\n")[:-1]
    latest = completed = failed = warning = terminal = None
    invalid_timestamp = False
    for line in lines:
        match = AIO_LINE.fullmatch(line.rstrip("\r"))
        if not match:
            continue
        stamp, level, message = match.groups()
        try:
            datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            invalid_timestamp = True
            continue
        event = AIO_EVENTS.get((level, message))
        if level == "INFO" and AIO_COMPLETED.fullmatch(message):
            event = "completion_reported"
        elif level == "WARN" and AIO_FAILED.fullmatch(message):
            event = "sync_failure_reported"
        elif event is None and level in ("WARN", "ERROR"):
            event = "unclassified_warning_or_error"
        if event is None:
            continue
        latest = {"event": event, "local_time": stamp}
        if event == "completion_reported":
            completed = terminal = latest
        elif event in AIO_FAILURES:
            failed = terminal = latest
        elif event == "unclassified_warning_or_error":
            warning = latest

    return {
        "latest_recognized_event": latest,
        "last_reported_completion": completed,
        "last_reported_failure": failed,
        "last_terminal_event": terminal,
        "last_unclassified_warning": warning,
        "partial_final_line": partial_tail,
        "invalid_event_timestamp": invalid_timestamp,
        "native_exit_verified": False,
        "live_state_verified": False,
        "execution_authorized": False,
    }


def _snapshot_signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_mode, info.st_uid, info.st_nlink)


def observe_aio_file(path: Path = AIO_LOG, *, expected_uid: int = 0) -> dict:
    """Read a bounded stable snapshot; CLI exposes only the fixed AIO path.

    expected_uid and path are injectable for isolated tests, not remote or
    command-line input. No read of rotated archives or automatic log discovery.
    """
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Noncanonical or redirected log path")
    parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        parent = os.fstat(parent_fd)
        if parent.st_uid != expected_uid or parent.st_mode & 0o022:
            raise ValueError("Untrusted log directory")
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=parent_fd)
        try:
            before = os.fstat(fd)
            if (not stat.S_ISREG(before.st_mode) or before.st_uid != expected_uid
                    or before.st_mode & 0o022 or before.st_nlink != 1):
                raise ValueError("Untrusted log file")
            offset = max(0, before.st_size - MAX_INPUT)
            raw = os.pread(fd, before.st_size - offset, offset)
            after = os.fstat(fd)
            current = os.stat(path, follow_symlinks=False)
            if (len(raw) != before.st_size - offset
                    or _snapshot_signature(before) != _snapshot_signature(after)
                    or _snapshot_signature(before) != _snapshot_signature(current)):
                raise ValueError("Log changed while reading; observation unavailable")
        finally:
            os.close(fd)
    finally:
        os.close(parent_fd)

    # A byte-limited tail can start mid-record or mid-UTF-8 character.
    # Discard its first line conservatively rather than invent an event.
    if offset:
        _, separator, raw = raw.partition(b"\n")
        if not separator:
            raw = b""
    result = inspect_aio_log(raw)
    return {**result, "observation_state": aio_observation_state(result),
            "source": "aio_log_file", "tail_limited": bool(offset),
            "bytes_examined": len(raw), "source_mtime_epoch": before.st_mtime_ns // 10**9,
            "source_size_bytes": before.st_size}


def aio_observation_state(observation: dict) -> str:
    """Never turn a log-only observation into a verified health verdict."""
    terminal = observation.get("last_terminal_event") or {}
    latest = observation.get("latest_recognized_event") or {}
    if terminal.get("event") in AIO_FAILURES or (
            latest.get("event") == "unclassified_warning_or_error"):
        return "review_required"
    if observation.get("partial_final_line") or observation.get("invalid_event_timestamp"):
        return "inconclusive"
    if latest.get("event") == "completion_reported":
        return "completion_reported_only"
    return "inconclusive"


def schedule_state(*, now: int, due: int, deadline: int,
                   last_verified_success: int | None, active: bool | None) -> str:
    """Evaluate one supplied schedule window, not a cron expression.

    due/deadline must be calculated by a future trusted scheduler adapter.
    A running job past deadline is overdue, not authorization to kill it.
    """
    if not all(_timestamp(v) for v in (now, due, deadline)) or deadline < due:
        raise ValueError("Invalid schedule window")
    if last_verified_success is not None and (
            not _timestamp(last_verified_success) or last_verified_success > now):
        raise ValueError("Invalid last verified success")
    if active is not None and type(active) is not bool:
        raise ValueError("Invalid activity state")
    if last_verified_success is not None and last_verified_success >= due:
        return "verified_success_in_window"
    if now < due:
        return "not_due"
    if now < deadline:
        return "awaiting_completion"
    return {True: "overdue_running", False: "overdue_no_verified_success",
            None: "overdue_activity_unknown"}[active]


def _private_file(path: Path) -> None:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
        raise ValueError("Unsafe ledger file")


def _private_directory(path: Path) -> Path:
    if os.geteuid() == 0:
        raise ValueError("Ledger must run unprivileged")
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Use an absolute canonical private directory")
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Ledger directory must be owned by caller, mode 0700")
    return path


def _encode(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def record_run(directory: Path, value: dict) -> dict:
    """Explicit offline write to a caller-owned private ledger only.

    No automatic incident closure, pruning, external export or raw log display.
    """
    result = classify_run(value)
    return _store_observation(directory, value["target"], value["run_id"],
                              value, result)


def record_aio(directory: Path) -> dict:
    """Record distinct sanitized observations, not raw logs or repair authority."""
    _private_directory(directory)
    try:
        observed = observe_aio_file()
    except (OSError, ValueError):
        # Preserve a missing/unstable/unreadable source as a visible observation.
        # No exception text, paths or log content enters the ledger.
        observed = {"source": "aio_log_file", "observation_state": "source_unavailable",
                    "last_reported_failure": None, "native_exit_verified": False,
                    "live_state_verified": False, "execution_authorized": False}
    # File size/mtime changes alone must not generate new semantic observations.
    stable = {key: value for key, value in observed.items()
              if key not in {"bytes_examined", "source_mtime_epoch", "source_size_bytes"}}
    run_id = hashlib.sha256(_encode(stable).encode("ascii")).hexdigest()
    stored = _store_observation(directory, AIO_TARGET, run_id, stable, stable)
    return {**observed, "recorded": stored["recorded"],
            "evidence_sha256": stored["evidence_sha256"],
            "historical_failure_recorded": stored["historical_failure_recorded"],
            "incident_closure_authorized": False}


def _store_observation(directory: Path, target: str, run_id: str,
                       value: dict, result: dict) -> dict:
    payload = _encode(value)
    if len(payload.encode("ascii")) > MAX_INPUT:
        raise ValueError("Encoded capture exceeds ledger limit")
    digest = hashlib.sha256(payload.encode("ascii")).hexdigest()
    directory = _private_directory(directory)
    path = directory / DB_NAME
    # The private directory is exclusively controlled by this unprivileged
    # account. Reject redirected/shared files and unexpected SQLite sidecars.
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        created = False
    else:
        os.close(fd)
        created = True
    _private_file(path)
    for suffix in ("-journal", "-wal", "-shm"):
        sidecar = directory / (DB_NAME + suffix)
        if os.path.lexists(sidecar):
            _private_file(sidecar)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        try:
            identity = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if created:
                if identity or version or db.execute(
                        "SELECT name FROM sqlite_master").fetchone():
                    raise ValueError("Unexpected new ledger contents")
                db.execute("CREATE TABLE observations (target TEXT NOT NULL, "
                           "run_id TEXT NOT NULL, digest TEXT NOT NULL, "
                           "capture TEXT NOT NULL, summary TEXT NOT NULL, "
                           "PRIMARY KEY(target, run_id))")
                db.execute(f"PRAGMA application_id={APP_ID}")
                db.execute(f"PRAGMA user_version={DB_VERSION}")
            elif identity != APP_ID or version != DB_VERSION:
                raise ValueError("Not a supported agent ledger")
            schema = db.execute(
                "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if schema != [("table", "observations")]:
                raise ValueError("Unexpected ledger schema")
            pagesize = db.execute("PRAGMA page_size").fetchone()[0]
            max_pages = MAX_DB_BYTES // pagesize
            if db.execute("PRAGMA page_count").fetchone()[0] > max_pages:
                raise ValueError("Ledger storage limit reached")
            db.execute(f"PRAGMA max_page_count={max_pages}")
            old = db.execute("SELECT digest FROM observations WHERE target=? AND run_id=?",
                             (target, run_id)).fetchone()
            if old is not None and old[0] != digest:
                raise ValueError("Conflicting capture for existing run; original preserved")
            if old is None:
                db.execute("INSERT INTO observations VALUES (?, ?, ?, ?, ?)",
                           (target, run_id, digest, payload, _encode(result)))
            history = None
            if target == AIO_TARGET:
                # A later completion, missing source or rotated log does not
                # erase earlier reported failures or authorize incident closure.
                history = db.execute(
                    "SELECT 1 FROM observations WHERE target=? AND "
                    "json_type(capture, '$.last_reported_failure')='object' LIMIT 1",
                    (AIO_TARGET,)).fetchone() is not None
            db.commit()
        except BaseException:
            db.rollback()
            raise
    stored = {**result, "recorded": old is None, "evidence_sha256": digest}
    if history is not None:
        stored["historical_failure_recorded"] = history
    return stored


def poll_legacy_aio(directory):
    result = record_aio(directory)
    result = {**result, "observed_at_epoch": int(time.time()),
              "monitor_mode": "observation_only"}
    print(_encode(result), flush=True)
    return result.get("observation_state") != "source_unavailable"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("inspect-run", help="Read a reviewed JSON capture from stdin")
    sub.add_parser("inspect-aio-log", help="Summarize reviewed AIO log excerpt from stdin")
    sub.add_parser("observe-aio", help="Read the fixed local AIO log without mutation")
    aio = sub.add_parser("record-aio", help="Observe fixed AIO log and retain sanitized history")
    aio.add_argument("--state-dir", required=True, type=Path)
    poll = sub.add_parser("poll-aio", help="Record AIO observation and emit compact heartbeat")
    poll.add_argument("--state-dir", required=True, type=Path)
    record = sub.add_parser("record-run", help="Explicitly save capture in private ledger")
    record.add_argument("--state-dir", required=True, type=Path)
    due = sub.add_parser("schedule", help="Evaluate a supplied schedule window")
    for arg in ("now", "due", "deadline"):
        due.add_argument("--" + arg, required=True, type=int)
    due.add_argument("--last-verified-success", type=int)
    due.add_argument("--active", choices=("yes", "no", "unknown"), default="unknown")
    args = parser.parse_args(argv)
    try:
        if args.command == "schedule":
            result = {"state": schedule_state(
                now=args.now, due=args.due, deadline=args.deadline,
                last_verified_success=args.last_verified_success,
                active={"yes": True, "no": False, "unknown": None}[args.active]),
                "execution_authorized": False, "live_state_verified": False}
        elif args.command == "inspect-aio-log":
            result = inspect_aio_log(sys.stdin.buffer.read(MAX_INPUT + 1))
        elif args.command == "observe-aio":
            if os.geteuid() == 0:
                raise ValueError("Live observation must run unprivileged")
            result = observe_aio_file()
        elif args.command == "poll-aio":
            # Retain the exact service entrypoint and isolated Python mode.
            if __name__ == "__main__":
                sys.path.insert(0, str(Path(__file__).resolve().parent))
            from awtserver_agent_scheduled import run_monitor
            return int(not run_monitor(args.state_dir, poll_legacy_aio))
        elif args.command == "record-aio":
            result = record_aio(args.state_dir)
        else:
            capture = read_run(sys.stdin.buffer)
            result = (classify_run(capture) if args.command == "inspect-run"
                      else record_run(args.state_dir, capture))
        print(json.dumps(result, indent=2), flush=True)
        return int(result.get("observation_state") == "source_unavailable")
    except (OSError, ValueError, TypeError, sqlite3.Error, RecursionError):
        # Never echo raw input or private paths, even on malformed evidence.
        print("ERROR: invalid evidence or unavailable private ledger", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
