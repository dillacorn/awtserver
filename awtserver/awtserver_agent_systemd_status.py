"""Read-only systemd status of a small operator-selected service list.

The remote tool has no arguments. The root-controlled selection is optional.
Only the existing fixed unprivileged systemctl show query is permitted.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time

import awtserver_agent_native_status as native
import awtserver_agent_services as services

SELECTION = Path("/etc/awtserver-agent/systemd-observation.json")
MAX_UNITS = 8
MAX_SECONDS = 15
REFUSALS = (OSError, ValueError, TypeError, KeyError, OverflowError,
            RecursionError, subprocess.SubprocessError)


def validate_selection(value):
    if (type(value) is not dict or set(value) != {"schema_version", "units"}
            or not native.integer(value["schema_version"], 1, 1)
            or type(value["units"]) is not list or not 1 <= len(value["units"]) <= MAX_UNITS):
        raise ValueError("Invalid systemd observation selection")
    units = [services.valid_unit(unit) for unit in value["units"]]
    if len(set(units)) != len(units):
        raise ValueError("Duplicate unit")
    return tuple(units)


def read_selection():
    return validate_selection(native.read_snapshot_data(SELECTION))


def sample(unit, deadline):
    def read():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("Systemd observation deadline")
        return services.read_unit(unit, timeout=min(5, remaining))

    row = {"unit": unit, "state": "unknown", "result": "unknown",
           "observation_state": "source_unavailable"}
    try:
        first = read()
        if read() != first or time.monotonic() > deadline:
            return row
    except REFUSALS:
        return row
    row.update(state=first["ActiveState"], result=first["Result"],
               observation_state="unit_state_observed")
    return row


def observe_status():
    if os.geteuid() == 0:
        raise ValueError("Systemd observation must run unprivileged")
    start = time.time()
    deadline = time.monotonic() + MAX_SECONDS
    report = {"source": "selected_systemd_units", "observed_at_epoch": int(start),
              "observation_state": "source_unavailable", "coverage_complete": False,
              "application_health_verified": False, "intentional_stop_verified": False,
              "execution_authorized": False, "incident_closure_authorized": False}
    try:
        units = read_selection()
        rows = [sample(unit, deadline) for unit in units]
        if read_selection() != units or time.time() < start:
            return report
    except REFUSALS:
        return report
    observed = [row for row in rows if row["observation_state"] == "unit_state_observed"]
    review = sum(row["state"] != "active" or row["result"] != "success"
                 for row in observed)
    complete = len(observed) == len(units)
    report.update(units=rows, selected_count=len(units), observed_count=len(observed),
                  review_count=review, coverage_complete=complete,
                  observation_state="review_required" if review else
                  "status_reported_only" if complete else
                  "inconclusive" if observed else "source_unavailable")
    return report

