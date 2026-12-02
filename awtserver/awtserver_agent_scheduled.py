"""Optional notification producers within the existing read-only pilot timer.

No root filesystem observation from a sandboxed mount namespace, delivery,
network, Docker access, recovery authority or additional scheduler.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import awtserver_agent_native_status as native
import awtserver_agent_notifications as queue

SELECTION = Path("/etc/awtserver-agent/scheduled-observation.json")
CHECKS = ("aio", "systemd")
ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError,
          sqlite3.Error, subprocess.SubprocessError)


def read_selection():
    try:
        value = native.read_snapshot_data(SELECTION)
    except FileNotFoundError:
        # Missing policy disables optional producers, not the legacy observer.
        # A dangling symlink or invalid existing file is not a missing policy.
        if os.path.lexists(SELECTION):
            raise ValueError("Invalid scheduled selection")
        return True, ()
    if (type(value) is not dict or not native.integer(value.get("schema_version"), 1, 2)
            or type(value.get("checks")) is not list
            or any(type(check) is not str or check not in CHECKS for check in value["checks"])
            or len(set(value["checks"])) != len(value["checks"])):
        raise ValueError("Invalid scheduled selection")
    if value["schema_version"] == 1 and set(value) == {"schema_version", "checks"}:
        return True, tuple(check for check in CHECKS if check in value["checks"])
    if (value["schema_version"] == 2 and set(value) == {"schema_version", "checks", "legacy_aio"}
            and value["legacy_aio"] is False and value["checks"] == ["systemd"]):
        return False, ("systemd",)
    raise ValueError("Invalid scheduled selection")


def poll_selected(directory, *, policy=None):
    try:
        selected = read_selection()
        if policy is not None and selected != policy:
            raise ValueError("Scheduled selection changed")
        legacy_aio, checks = selected
    except ERRORS:
        print("ERROR: optional scheduled observation selection refused", file=sys.stderr)
        return False
    if not checks:
        return True
    if os.geteuid() == 0:
        print("ERROR: scheduled observation must run unprivileged", file=sys.stderr)
        return False
    outcomes = {}
    for check in checks:
        try:
            if read_selection() != selected:
                raise ValueError("Scheduled selection changed")
            action = {"aio": queue.poll_aio, "systemd": queue.poll_systemd}[check]
            report = action(directory)
            if (report.get("delivery_attempted") is not False
                    or report.get("execution_authorized") is not False
                    or report.get("incident_closure_authorized") is not False):
                raise ValueError("Unexpected observation authority")
            # A standalone systemd monitor must actually observe its selected
            # units. Queuing an unavailable-evidence alert is not a smoke pass.
            complete = report.get("coverage_complete")
            outcomes[check] = {"state": ("poll_incomplete" if not legacy_aio
                                        and complete is not True else "poll_completed"),
                               "pending_count": report["pending_count"]}
            if check == "systemd":
                outcomes[check]["coverage_complete"] = complete is True
        except ERRORS:
            outcomes[check] = {"state": "poll_failed"}
    print(json.dumps({"monitor_mode": "scheduled_notifications",
                      "checks": outcomes, "delivery_attempted": False,
                      "execution_authorized": False,
                      "incident_closure_authorized": False}, sort_keys=True), flush=True)
    return all(row["state"] == "poll_completed" for row in outcomes.values())


def run_monitor(directory, legacy_poll):
    # A bad optional policy never silently disables the original observer.
    try:
        policy = read_selection()
    except ERRORS:
        legacy_poll(directory)
        print("ERROR: optional scheduled observation selection refused", file=sys.stderr)
        return False
    legacy_aio, _ = policy
    legacy_ok = True
    if legacy_aio:
        try:
            legacy_ok = legacy_poll(directory)
        except ERRORS:
            legacy_ok = False
            print("ERROR: legacy AIO observation unavailable", file=sys.stderr)
    optional_ok = poll_selected(directory, policy=policy)
    return legacy_ok and optional_ok
