"""Private root pressure episodes and durable change events; no repair authority.

Only fresh local observations enter this ledger. Boot/mount scope changes
require review; no automatic cross-reboot enrollment or reset.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid

import awtserver_agent_incidents as storage
import awtserver_agent_storage_pressure as pressure

DB_NAME = "storage-pressure.sqlite3"
APP_ID = 0x41575450
VERSION = 1
MAX_DB_BYTES = 16 * 1024 * 1024
SCHEMA = (
    """CREATE TABLE scope (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        selection TEXT NOT NULL, context TEXT NOT NULL,
        mount_id INTEGER, last_seen INTEGER NOT NULL, hold TEXT
    )""",
    """CREATE TABLE episodes (
        incident_id TEXT PRIMARY KEY NOT NULL,
        first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL,
        first_report TEXT NOT NULL, last_report TEXT NOT NULL,
        last_key TEXT NOT NULL, below_seen INTEGER
    )""",
    """CREATE UNIQUE INDEX one_open_pressure ON episodes((1)) WHERE below_seen IS NULL""",
    """CREATE TABLE events (
        event_id TEXT PRIMARY KEY NOT NULL,
        incident_id TEXT NOT NULL REFERENCES episodes(incident_id),
        observed_at INTEGER NOT NULL, kind TEXT NOT NULL, report TEXT NOT NULL
    )""",
)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@contextmanager
def transaction(directory):
    directory = storage._private_directory(directory)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / DB_NAME
        try:
            new = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                          os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(new)
            os.fsync(fd)
        storage._private_file(path)
        if path.stat().st_size > MAX_DB_BYTES:
            raise ValueError("Pressure ledger storage limit")
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = directory / (DB_NAME + suffix)
            if os.path.lexists(sidecar):
                storage._private_file(sidecar)
                if suffix != "-journal" or sidecar.stat().st_size > 2 * MAX_DB_BYTES:
                    raise ValueError("Unexpected pressure ledger sidecar")
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise ValueError("Unexpected ledger journal mode")
            db.execute("BEGIN IMMEDIATE")
            try:
                ident = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                objects = db.execute("SELECT sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
                if not ident and not version and not objects:
                    for statement in SCHEMA:
                        db.execute(statement)
                    db.execute(f"PRAGMA application_id={APP_ID}")
                    db.execute(f"PRAGMA user_version={VERSION}")
                elif ((ident, version) != (APP_ID, VERSION)
                      or sorted(x[0] for x in objects) != sorted(SCHEMA)):
                    raise ValueError("Unexpected pressure ledger identity or schema")
                pages = MAX_DB_BYTES // db.execute("PRAGMA page_size").fetchone()[0]
                if db.execute("PRAGMA page_count").fetchone()[0] > pages:
                    raise ValueError("Pressure ledger storage limit")
                db.execute(f"PRAGMA max_page_count={pages}")
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
    finally:
        os.close(fd)


def context():
    boot = pressure.bounded_read("/proc/sys/kernel/random/boot_id", 128).decode("ascii").strip()
    namespace = os.readlink("/proc/self/ns/mnt")
    if (not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot)
            or not re.fullmatch(r"mnt:\[[0-9]+\]", namespace)):
        raise ValueError("Missing boot or mount namespace identity")
    return encode([boot, namespace])


def unknown(now, reason):
    return {"schema": 1, "target": "root", "state": "unavailable",
            "reason": reason, "observed_at_epoch": now,
            "execution_authorized": False, "incident_closure_authorized": False}


def poll(directory, device, fstype, high=85, recovery=80):
    pressure.thresholds(high, recovery)
    if (type(device) is not str or not pressure.DEVICE.fullmatch(device)
            or type(fstype) is not str or fstype not in pressure.SUPPORTED):
        raise ValueError("Invalid root selection")
    selection = encode([device, fstype, high, recovery])
    with transaction(directory) as db:
        before = context()
        scope = db.execute("SELECT * FROM scope WHERE singleton=1").fetchone()
        if scope is not None and scope["selection"] != selection:
            raise ValueError("Selection changed; preserve existing ledger")
        # Do not sample a different boot/namespace under an old enrollment.
        report = None
        if scope is None or scope["context"] == before:
            report = pressure.observe_root(device, fstype, high, recovery)
        now = int(time.time())
        if scope is not None and now < scope["last_seen"]:
            raise ValueError("Clock moved backward; preserve ledger")
        hold = scope["hold"] if scope is not None else None
        mount = scope["mount_id"] if scope is not None else None
        if report is None or context() != before:
            hold = "identity_changed"
            report = unknown(now, hold)
        elif (type(report["observed_at_epoch"]) is not int
              or not 0 <= now - report["observed_at_epoch"] <= 30
              or (scope is not None and report["observed_at_epoch"] < scope["last_seen"])):
            report = unknown(now, "stale_observation")
        elif report["state"] == "unavailable":
            if mount is None:
                hold = hold or "initial_identity_unavailable"
        elif (report["device"], report["fstype"]) != (device, fstype):
            hold = "identity_changed"
            report = unknown(now, hold)
        elif mount is not None and report["mount_id"] != mount:
            hold = "identity_changed"
            report = unknown(now, hold)
        else:
            mount = report["mount_id"]
            if "read_only" in report["pressure"]:
                hold = hold or "read_only_observed"
        if scope is None:
            db.execute("INSERT INTO scope VALUES (1,?,?,?,?,?)",
                       (selection, before, mount, now, hold))
        else:
            db.execute("UPDATE scope SET mount_id=?,last_seen=?,hold=? WHERE singleton=1",
                       (mount, now, hold))

        row = db.execute("SELECT * FROM episodes WHERE below_seen IS NULL").fetchone()
        result = {"observation": report, "incident_id": None, "event_id": None,
                  "event_kind": None, "review_hold": hold, "episode_open": False,
                  "execution_authorized": False, "incident_closure_authorized": False,
                  "status": "no_open_pressure_episode"}
        state = report["state"]
        if hold:
            kind = "review_required"
            key = encode([kind, hold, state, report.get("pressure", []), report.get("reason")])
        elif state == "unavailable":
            kind = "observation_unavailable"
            key = encode([kind, report.get("reason")])
        elif state == "pressure":
            kind = "pressure_observed"
            key = encode([kind, report["pressure"]])
        elif state == "below_recovery_threshold" and row is not None:
            kind = "below_threshold_observed"
            key = encode([kind])
        elif state in ("between_thresholds", "below_recovery_threshold"):
            kind = None
            key = None
        else:
            raise ValueError("Unexpected observation state")

        if row is None and kind is None:
            return result
        payload = encode(report)
        if row is None:
            incident = uuid.uuid4().hex
            db.execute("INSERT INTO episodes VALUES (?,?,?,?,?,?,NULL)",
                       (incident, now, now, payload, payload, key))
            changed = True
        else:
            incident = row["incident_id"]
            changed = kind is not None and key != row["last_key"]
            db.execute("UPDATE episodes SET last_seen=?,last_report=?,last_key=? WHERE incident_id=?",
                       (now, payload, key if changed else row["last_key"], incident))
        result.update(incident_id=incident, episode_open=True, status="pressure_episode_open")
        if changed:
            event = uuid.uuid4().hex
            db.execute("INSERT INTO events VALUES (?,?,?,?,?)", (event, incident, now, kind, payload))
            result.update(event_id=event, event_kind=kind)
        if kind == "below_threshold_observed":
            db.execute("UPDATE episodes SET below_seen=? WHERE incident_id=?", (now, incident))
            result.update(episode_open=False, status="below_threshold_observed_not_repair_verified")
        elif hold:
            result["status"] = "review_required"
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--expected-device", required=True)
    parser.add_argument("--expected-fstype", required=True, choices=sorted(pressure.SUPPORTED))
    parser.add_argument("--high", type=int, default=85)
    parser.add_argument("--recovery", type=int, default=80)
    args = parser.parse_args(argv)
    try:
        result = poll(args.state_dir, args.expected_device, args.expected_fstype, args.high, args.recovery)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, OverflowError):
        print("ERROR: pressure ledger or evidence refused; no verified outcome", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 2 if result["episode_open"] else 0


if __name__ == "__main__":
    sys.exit(main())
