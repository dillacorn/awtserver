"""Fixed-path sanitized Docker status snapshot reader; never contacts Docker."""
from __future__ import annotations

import re
import time

import awtserver_agent_native_status as native

SNAPSHOT = native.SNAPSHOT.parent / "docker.json"
MAX_BYTES = 256 * 1024
MAX_CONTAINERS = 512
MAX_AGE = 300
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
STATES = {"created", "running", "paused", "restarting", "removing", "exited", "dead"}
HEALTH = {"none", "starting", "healthy", "unhealthy"}
FIELDS = {"name", "state", "health", "exit_code", "restart_count", "oom_killed",
          "compose_project", "compose_service"}


def valid_name(value):
    return type(value) is str and NAME.fullmatch(value) is not None


def validate_snapshot(value):
    if (type(value) is not dict
            or set(value) != {"schema_version", "captured_at_epoch", "containers"}
            or not native.integer(value["schema_version"], 1, 1)
            or not native.integer(value["captured_at_epoch"], 1, native.MAX_EPOCH)):
        raise ValueError("Invalid Docker snapshot")
    rows = value["containers"]
    if type(rows) is not list or len(rows) > MAX_CONTAINERS:
        raise ValueError("Invalid container count")
    names = set()
    for row in rows:
        if (type(row) is not dict or set(row) != FIELDS
                or not valid_name(row["name"]) or row["name"] in names
                or type(row["state"]) is not str or row["state"] not in STATES
                or type(row["health"]) is not str or row["health"] not in HEALTH
                or not native.integer(row["exit_code"], 0, 2**31 - 1)
                or not native.integer(row["restart_count"], 0, 2**31 - 1)
                or type(row["oom_killed"]) is not bool
                or any(row[k] is not None and not valid_name(row[k])
                       for k in ("compose_project", "compose_service"))):
            raise ValueError("Invalid container status row")
        names.add(row["name"])
    return {"schema_version": 1, "captured_at_epoch": value["captured_at_epoch"],
            "containers": sorted((dict(row) for row in rows), key=lambda row: row["name"])}


def read_snapshot():
    return validate_snapshot(native.read_snapshot_data(SNAPSHOT, limit=MAX_BYTES))


def observe_status():
    now = int(time.time())
    report = {"source": "docker_status_snapshot", "observed_at_epoch": now,
              "live_state_verified": False, "application_health_verified": False,
              "intentional_stop_verified": False, "execution_authorized": False,
              "incident_closure_authorized": False}
    try:
        snapshot = validate_snapshot(read_snapshot())
        age = now - snapshot["captured_at_epoch"]
        if age < 0:
            raise ValueError("Future snapshot")
        review = sum(row["state"] != "running" or row["health"] in ("starting", "unhealthy")
                     or row["oom_killed"] for row in snapshot["containers"])
        report.update(snapshot, snapshot_age_seconds=age,
                      container_count=len(snapshot["containers"]), review_count=review,
                      observation_state="stale" if age > MAX_AGE else
                      "review_required" if review else "status_reported_only")
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        report["observation_state"] = "source_unavailable"
    return report

