"""One-shot, read-only observation of explicitly selected systemd services.

No unit discovery, root execution, log access, Docker socket, or service mutation.
The operator selects the exact target and declares maintenance state.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

import awtserver_agent_diagnostics as diagnostics

UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}\.service")
PROPERTIES = ("Id", "LoadState", "ActiveState", "SubState", "Result",
              "StateChangeTimestampMonotonic", "InvocationID")
STATES = {"active", "inactive", "failed", "activating", "deactivating",
          "reloading", "maintenance", "refreshing"}


def valid_unit(unit):
    if type(unit) is not str or not UNIT.fullmatch(unit) or unit.endswith("@.service"):
        raise ValueError("Expected exact service unit name")
    return unit


def parse_show(raw, unit):
    if type(raw) is not bytes or len(raw) > 4096:
        raise ValueError("Unexpected systemd response size")
    values = {}
    for line in raw.decode("ascii").splitlines():
        key, sep, value = line.partition("=")
        if not sep or key not in PROPERTIES or key in values:
            raise ValueError("Unexpected systemd property")
        values[key] = value
    if (set(values) != set(PROPERTIES) or values["Id"] != unit
            or values["LoadState"] != "loaded" or values["ActiveState"] not in STATES
            or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", values["SubState"])
            or values["Result"] not in diagnostics.UNIT_RESULTS
            or not re.fullmatch(r"[0-9]{1,20}", values["StateChangeTimestampMonotonic"])
            or not re.fullmatch(r"(?:[0-9a-f]{32})?", values["InvocationID"])):
        raise ValueError("Unverified unit identity or state")
    return values


def read_unit(unit, *, timeout=5):
    valid_unit(unit)
    if type(timeout) not in (int, float) or not 0 < timeout <= 5:
        raise ValueError("Invalid systemd query timeout")
    if os.geteuid() == 0:
        raise ValueError("Collector must run unprivileged")
    result = subprocess.run(
        ["/usr/bin/systemctl", "--system", "--no-pager", "--no-ask-password", "--all", "show",
         "--property=" + ",".join(PROPERTIES), "--", unit],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, timeout=timeout, check=True)
    return parse_show(result.stdout, unit)


def observe(unit, maintenance="unknown", dependency=None):
    valid_unit(unit)
    if dependency is not None:
        valid_unit(dependency)
        if dependency == unit:
            raise ValueError("Dependency must be a different unit")
    if maintenance not in diagnostics.FIELDS["maintenance"]:
        raise ValueError("Invalid maintenance state")
    if os.geteuid() == 0:
        raise ValueError("Collector must run unprivileged")
    report = {"unit": unit, "dependency_unit": dependency, "maintenance": maintenance,
              "unit_state": "unknown", "dependency_unit_state": "unknown",
              "unit_result": "unknown", "application_health_verified": False,
              "execution_authorized": False, "inference_eligible": False,
              "diagnostic_evidence": None, "reason": "observation_unavailable"}
    try:
        first = read_unit(unit)
        dep = read_unit(dependency) if dependency else None
        second = read_unit(unit)
        if first != second or (dep is not None and dep != read_unit(dependency)):
            report["reason"] = "state_changed_during_observation"
            return report
    except (OSError, ValueError, subprocess.SubprocessError):
        return report
    state = first["ActiveState"]
    dep_state = dep["ActiveState"] if dep else "not_configured"
    report.update(unit_state=state, dependency_unit_state=dep_state,
                  unit_result=first["Result"], observed_at_epoch=int(time.time()))
    if state != "failed":
        report["reason"] = "no_unit_failure_observed" if state == "active" else "unit_state_requires_review"
        return report
    if first["Result"] in ("success", "unknown"):
        report["reason"] = "inconsistent_failure_state"
        return report
    evidence = {"health": "failed", "dependency": "unknown", "maintenance": maintenance,
                "restart": "unknown", "recent_change": "unknown", "service_error": "unknown",
                "unit_result": first["Result"], "dependency_unit_state": dep_state,
                "observed_at_epoch": report["observed_at_epoch"]}
    diagnostics.validate(evidence, int(time.time()))
    report["diagnostic_evidence"] = evidence
    report["baseline"] = diagnostics.baseline_advice(evidence)
    if maintenance != "no":
        report["reason"] = "maintenance_or_intent_unknown"
    elif dep_state not in ("active", "failed", "not_configured"):
        report["reason"] = "dependency_state_uncertain"
    elif dep_state == "failed":
        report["reason"] = "known_dependency_failure_review_first"
    elif first["Result"] in ("oom-kill", "resources"):
        report["reason"] = "known_resource_failure_review_first"
    else:
        report.update(inference_eligible=True, reason="unresolved_unit_failure")
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("unit")
    parser.add_argument("--dependency")
    parser.add_argument("--maintenance", choices=("yes", "no", "unknown"), default="unknown")
    parser.add_argument("--handoff", action="store_true",
                        help="Emit only eligible typed model evidence; status 3 means no inference")
    args = parser.parse_args(argv)
    try:
        report = observe(args.unit, args.maintenance, args.dependency)
    except ValueError:
        print("ERROR: service observation refused", file=sys.stderr)
        return 1
    if args.handoff:
        if not report["inference_eligible"]:
            return 3
        print(json.dumps(report["diagnostic_evidence"], sort_keys=True))
    else:
        print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
