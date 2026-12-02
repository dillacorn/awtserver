"""Local read-only diagnostic contract for a future MCP transport.

No network listener, database access, arbitrary paths, arbitrary command
execution or repair. Selected systemd observations use a fixed read-only query. Run under a separate unprivileged identity, never the ledger owner.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
import re
import sys
import time

import awtserver_agent_incidents as incidents
import awtserver_agent_native_status as native
import awtserver_agent_storage_pressure as storage
import awtserver_agent_docker_status as docker_status
import awtserver_agent_systemd_status as systemd_status
import awtserver_agent_backup_status as backup_status

EVENT_FIELDS = ("latest_recognized_event", "last_reported_completion",
                "last_reported_failure", "last_terminal_event",
                "last_unclassified_warning")
EVENTS = frozenset(incidents.AIO_EVENTS.values()) | {
    "completion_reported", "sync_failure_reported", "unclassified_warning_or_error"}
STATES = {"review_required", "completion_reported_only", "inconclusive"}


def project_event(value):
    if value is None:
        return None
    if (type(value) is not dict or set(value) != {"event", "local_time"}
            or value["event"] not in EVENTS
            or type(value["local_time"]) is not str
            or len(value["local_time"]) != 19):
        raise ValueError("Invalid event")
    stamp = datetime.strptime(value["local_time"], "%Y-%m-%d %H:%M:%S")
    if stamp.isoformat(sep=" ") != value["local_time"]:
        raise ValueError("Invalid event time")
    return {"event": value["event"], "local_time": value["local_time"]}


def project_observation(value: dict) -> dict:
    if value["observation_state"] not in STATES:
        raise ValueError("Invalid observation state")
    result = {name: project_event(value[name]) for name in EVENT_FIELDS}
    for name in ("partial_final_line", "invalid_event_timestamp", "tail_limited"):
        if type(value[name]) is not bool:
            raise ValueError("Invalid observation flag")
        result[name] = value[name]
    for name, limit in (("bytes_examined", incidents.MAX_INPUT),
                        ("source_mtime_epoch", 253402300799),
                        ("source_size_bytes", 2**63 - 1)):
        number = value[name]
        if type(number) is not int or not 0 <= number <= limit:
            raise ValueError("Invalid observation metadata")
        result[name] = number
    if result["bytes_examined"] > result["source_size_bytes"]:
        raise ValueError("Invalid observation coverage")
    if incidents.aio_observation_state(result) != value["observation_state"]:
        raise ValueError("Inconsistent observation state")
    result["observation_state"] = value["observation_state"]
    return result


def observe_root_storage():
    """Separate visible capacity from namespace-specific write protection.

    Never turn a sandbox's read-only bind mount into a host storage fault.
    The local collector and its enrolled pressure policy remain unchanged.
    """
    report = storage.observe_current_root()
    result = {**report, "host_root_identity_verified": False,
              "host_root_write_state_verified": False,
              "namespace_read_only": None}
    if report.get("observation_state") != "capacity_observed":
        return result
    result["namespace_read_only"] = "read_only" in report["pressure"]
    pressure = [kind for kind in report["pressure"] if kind != "read_only"]
    result["pressure"] = pressure
    if pressure:
        result["pressure_state"] = "pressure"
    elif max(report["bytes"]["used_percent"], report["inodes"]["used_percent"]) <= report["preview_recovery_percent"]:
        result["pressure_state"] = "below_recovery_threshold"
    else:
        result["pressure_state"] = "between_thresholds"
    return result


def cpu_counters():
    """Read only the bounded aggregate CPU row, never individual CPU/process rows."""
    with open("/proc/stat", "rb") as stream:
        line = stream.readline(513)
    fields = line.split()
    if (not line.endswith(b"\n") or len(line) > 512 or fields[0:1] != [b"cpu"]
            or not 9 <= len(fields) <= 11
            or any(re.fullmatch(rb"[0-9]{1,20}", item) is None for item in fields[1:])):
        raise ValueError("Invalid aggregate CPU counters")
    # Linux guest and guest_nice are already included in user/nice.
    return tuple(int(item) for item in fields[1:9])


def sample_cpu_busy():
    """One-second aggregate utilization sample; not a continuous measurement."""
    first = cpu_counters()
    time.sleep(1)
    second = cpu_counters()
    deltas = [b - a for a, b in zip(first, second)]
    total = sum(deltas)
    if total <= 0 or min(deltas) < 0:
        raise ValueError("CPU counters regressed or did not advance")
    # Do not call I/O wait CPU execution. Steal time remains non-idle pressure.
    return 100 * (total - deltas[3] - deltas[4]) // total


def observe_system_resources(*, sample_cpu=False):
    """Bounded aggregate procfs evidence, not per-process or cgroup accounting."""
    report = {"source": "local_procfs", "observation_state": "source_unavailable",
              "observed_at_epoch": int(time.time()), "scope": "visible_procfs",
              "cgroup_limits_verified": False, "execution_authorized": False,
              "incident_closure_authorized": False}
    try:
        fields = {}
        keys = (b"MemTotal", b"MemAvailable", b"SwapTotal", b"SwapFree")
        for line in storage.bounded_read("/proc/meminfo", 32768).splitlines():
            key, _, _ = line.partition(b":")
            if key not in keys:
                continue
            match = re.fullmatch(rb"[A-Za-z]+:[ \t]+([0-9]{1,16})[ \t]+kB", line)
            if match is None or key in fields:
                raise ValueError("Invalid memory evidence")
            fields[key] = int(match[1]) * 1024
        if set(fields) != set(keys):
            raise ValueError("Missing memory evidence")
        total, available, swap, free = (fields[key] for key in keys)
        if not (0 < total < 2**63 and 0 <= available <= total
                and 0 <= free <= swap < 2**63):
            raise ValueError("Inconsistent memory evidence")
        load = storage.bounded_read("/proc/loadavg", 256).split()
        uptime = storage.bounded_read("/proc/uptime", 256).split()
        if (len(load) != 5 or len(uptime) != 2 or
                any(re.fullmatch(rb"[0-9]{1,10}\.[0-9]{2}", part) is None
                    for part in load[:3] + uptime)):
            raise ValueError("Invalid load or uptime evidence")
        cpus = os.cpu_count()
        if not native.integer(cpus, 1, 1048576):
            raise ValueError("Unavailable CPU count")
        report.update(observation_state="resources_observed",
                      memory_total_bytes=total, memory_available_bytes=available,
                      swap_total_bytes=swap, swap_free_bytes=free,
                      load_average=[float(part) for part in load[:3]],
                      visible_logical_cpus=cpus,
                      uptime_seconds=int(uptime[0].split(b".")[0]))
    except (OSError, ValueError, TypeError, OverflowError):
        pass
    if sample_cpu:
        try:
            report["cpu_busy_percent"] = sample_cpu_busy()
        except (OSError, ValueError, TypeError, OverflowError):
            report["cpu_busy_percent"] = None
    return report


# Separate root-published history snapshots; never open either private ledger.
HISTORY_SERVICE = native.SNAPSHOT.parent / "service-history.json"
HISTORY_ALERTS = native.SNAPSHOT.parent / "notification-history.json"
HISTORY_LIMIT = 32
HISTORY_BYTES = 128 * 1024
HISTORY_AGE = 900
HISTORY_OUTCOMES = {"not_reserved", "pending_reconciliation", "interrupted",
                    "superseded_by_observation", "model_unavailable_or_invalid", "advisory_only"}
HISTORY_ALERT_KINDS = {
    "root_capacity", "root_inodes", "root_read_only", "root_unavailable",
    "unit_failed", "unit_unavailable", "systemd_unavailable", "docker_failed",
    "docker_unhealthy", "docker_missing", "docker_unavailable",
    "failure_or_warning", "overdue_completion", "evidence_unavailable",
    "resource_cpu", "resource_ram", "resource_swap", "resource_unavailable",
}


def history_id(value):
    if type(value) is not str or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("Invalid history ID")
    return value


def validate_history(value, source):
    if (type(value) is not dict or set(value) != {"schema_version", "captured_at_epoch", "entries", "more"}
            or not native.integer(value["schema_version"], 1, 1)
            or not native.integer(value["captured_at_epoch"], 1, native.MAX_EPOCH)
            or type(value["more"]) is not bool or type(value["entries"]) is not list
            or len(value["entries"]) > HISTORY_LIMIT):
        raise ValueError("Invalid history snapshot")
    stamp = value["captured_at_epoch"]
    diag = systemd_status.services.diagnostics
    seen = set()
    for row in value["entries"]:
        if type(row) is not dict:
            raise ValueError("Invalid history entry")
        if source == "service":
            if set(row) != {"incident_id", "unit", "dependency_unit", "first_seen", "last_seen",
                            "active_seen", "latest_state", "latest_result", "investigation",
                            "claim_evidence", "advice", "completed_at"}:
                raise ValueError("Invalid service history fields")
            identity = history_id(row["incident_id"])
            unit = systemd_status.services.valid_unit(row["unit"])
            dep = row["dependency_unit"]
            if dep is not None and systemd_status.services.valid_unit(dep) == unit:
                raise ValueError("Invalid history dependency")
            if (not native.integer(row["first_seen"], 1, stamp)
                    or not native.integer(row["last_seen"], row["first_seen"], stamp)
                    or (row["active_seen"] is not None and row["active_seen"] != row["last_seen"])
                    or row["latest_state"] not in systemd_status.services.STATES | {"unknown"}
                    or row["latest_result"] not in diag.UNIT_RESULTS
                    or row["investigation"] not in HISTORY_OUTCOMES
                    or (row["active_seen"] is not None and
                        (row["latest_state"], row["latest_result"]) != ("active", "success"))):
                raise ValueError("Invalid service history state")
            evidence = row["claim_evidence"]
            status = row["investigation"]
            if status == "not_reserved":
                if evidence is not None or row["completed_at"] is not None:
                    raise ValueError("Unexpected reservation evidence")
            else:
                if (type(evidence) is not dict
                        or not native.integer(evidence.get("observed_at_epoch"), 1, row["last_seen"])
                        or "unit_result" not in evidence):
                    raise ValueError("Invalid historical claim")
                # Validate at original evidence timestamp, never as current evidence.
                diag.validate(evidence, evidence["observed_at_epoch"])
                if evidence["maintenance"] != "no":
                    raise ValueError("Invalid historical maintenance evidence")
                if status == "pending_reconciliation":
                    if row["completed_at"] is not None:
                        raise ValueError("Pending claim has completion")
                elif not native.integer(row["completed_at"], evidence["observed_at_epoch"], stamp):
                    raise ValueError("Invalid historical completion")
            advice = row["advice"]
            if status == "advisory_only":
                if type(advice) is not dict or set(advice) != {"hypothesis", "next_check", "mode"}:
                    raise ValueError("Invalid historical advice")
                options = diag.candidates(evidence)
                if (advice["mode"] not in ("direct", "thinking") or advice["hypothesis"] not in options
                        or advice["next_check"] not in options[advice["hypothesis"]]["checks"]):
                    raise ValueError("Unsupported historical advice")
            elif advice is not None:
                raise ValueError("Unexpected historical advice")
        elif source == "alerts":
            if set(row) != {"event_id", "kind", "target", "observed_at", "delivery_state"}:
                raise ValueError("Invalid alert history fields")
            identity = history_id(row["event_id"])
            kind, target = row["kind"], row["target"]
            if (kind not in HISTORY_ALERT_KINDS or not native.integer(row["observed_at"], 1, stamp)
                    or row["delivery_state"] not in ("pending", "submitting", "submitted", "uncertain")):
                raise ValueError("Invalid historical alert")
            if kind.startswith("root_"):
                valid = target == "root"
            elif kind == "systemd_unavailable":
                valid = target == "@systemd"
            elif kind == "docker_unavailable":
                valid = target == "@docker"
            elif kind == "resource_unavailable":
                valid = target == "@resources"
            elif kind in ("resource_cpu", "resource_ram", "resource_swap"):
                valid = target == "resource:" + kind[9:]
            elif kind.startswith("unit_"):
                valid = systemd_status.services.valid_unit(target) == target
            elif kind.startswith("docker_"):
                valid = type(target) is str and target.startswith("docker:") and docker_status.valid_name(target[7:])
            else:
                valid = target is None
            if not valid:
                raise ValueError("Invalid alert target")
        else:
            raise ValueError("Unknown history source")
        if identity in seen:
            raise ValueError("Duplicate history ID")
        seen.add(identity)
    return value


def observe_incident_history():
    now = int(time.time())
    result = {"source": "published_incident_history", "observed_at_epoch": now,
              "observation_state": "source_unavailable", "sources": {},
              "correlations": [], "execution_authorized": False,
              "incident_closure_authorized": False, "live_state_verified": False,
              "delivery_verified": False}
    for source, path in (("service", HISTORY_SERVICE), ("alerts", HISTORY_ALERTS)):
        try:
            value = validate_history(native.read_snapshot_data(path, limit=HISTORY_BYTES), source)
            age = now - value["captured_at_epoch"]
            if not 0 <= age <= HISTORY_AGE:
                raise ValueError("Stale or future history export")
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            result["sources"][source] = {"state": "source_unavailable"}
        else:
            result["sources"][source] = {"state": "historical_snapshot", **value}
    available = [s for s in result["sources"].values() if s["state"] == "historical_snapshot"]
    if available:
        result["observation_state"] = "historical_snapshot" if len(available) == 2 else "partial_history"
    if len(available) == 2:
        episodes = result["sources"]["service"]["entries"]
        alerts = result["sources"]["alerts"]["entries"]
        for alert in alerts:
            if alert["kind"] != "unit_failed":
                continue
            matches = [e for e in episodes if e["unit"] == alert["target"]
                       and e["first_seen"] <= alert["observed_at"] <= e["last_seen"]
                       and (e["active_seen"] is None or alert["observed_at"] < e["active_seen"])]
            if len(matches) == 1:
                result["correlations"].append({"event_id": alert["event_id"],
                    "incident_id": matches[0]["incident_id"], "basis": "same_unit_observed_window",
                    "identity_verified": False})
    return result


def capabilities() -> dict:
    return {"mode": "observation_only", "tools": ["get_capabilities", "observe_snapraid", "observe_snapraid_status", "observe_root_storage", "observe_docker_status", "observe_systemd_status", "observe_aio_schedule", "observe_system_resources", "observe_incident_history"],
            "history_available": False, "history_snapshot_supported": True, "native_status_available": False,
            "repair_available": False, "model_required": False,
            "native_status_snapshot_supported": True, "network_listener_implemented": False}


def observe_snapraid() -> dict:
    result = {"source": "aio_log_file", "observed_at_epoch": int(time.time()),
              "native_exit_verified": False, "live_state_verified": False,
              "execution_authorized": False, "incident_closure_authorized": False,
              "historical_ledger_consulted": False}
    try:
        result.update(project_observation(incidents.observe_aio_file()))
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        result["observation_state"] = "source_unavailable"
    else:
        encoded = json.dumps(result, sort_keys=True, separators=(",", ":"))
        result["response_sha256"] = hashlib.sha256(encoded.encode("ascii")).hexdigest()
    return result


def dispatch(name: str, arguments: dict) -> dict:
    if os.geteuid() == 0:
        raise ValueError("Read-only diagnostic process must be unprivileged")
    if type(arguments) is not dict or arguments:
        raise ValueError("These tools accept no arguments")
    if name == "get_capabilities":
        return capabilities()
    if name == "observe_snapraid":
        return observe_snapraid()
    if name == "observe_snapraid_status":
        return native.observe_status()
    if name == "observe_root_storage":
        return observe_root_storage()
    if name == "observe_docker_status":
        return docker_status.observe_status()
    if name == "observe_systemd_status":
        return systemd_status.observe_status()
    if name == "observe_aio_schedule":
        return backup_status.observe_schedule(observe_snapraid)
    if name == "observe_system_resources":
        return observe_system_resources(sample_cpu=True)
    if name == "observe_incident_history":
        return observe_incident_history()
    raise ValueError("Unregistered tool")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tool", choices=("get_capabilities", "observe_snapraid", "observe_snapraid_status", "observe_root_storage", "observe_docker_status", "observe_systemd_status", "observe_aio_schedule", "observe_system_resources", "observe_incident_history"))
    args = parser.parse_args(argv)
    try:
        result = dispatch(args.tool, {})
    except ValueError:
        print("ERROR: diagnostic request refused", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return int(result.get("observation_state") == "source_unavailable")


if __name__ == "__main__":
    sys.exit(main())
