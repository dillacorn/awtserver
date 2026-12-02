"""Fixed-policy, bounded local service investigation cycle (source candidate).

No production installer, runtime provisioning, repair, or external API.
The existing broker and runtime-owner guards remain independent.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import awtserver_agent_native_status as native
import awtserver_agent_services as services
import awtserver_agent_service_ledger as ledger
import awtserver_agent_service_worker as worker
import awtserver_agent_service_broker as broker

POLICY = Path("/etc/awtserver-agent/service-investigation.json")
STATE = Path("/var/lib/awtserver-investigation")
SOCKET = Path("/run/awtserver-investigation/broker.sock")
MAX_UNITS = 8
CYCLE_LOCK = "service-cycle.lock"


def validate_policy(value):
    if (type(value) is not dict or set(value) != {"schema_version", "mode", "units"}
            or not native.integer(value["schema_version"], 1, 1)
            or value["mode"] not in ("off", "direct")
            or type(value["units"]) is not list or not 1 <= len(value["units"]) <= MAX_UNITS):
        raise ValueError("Invalid investigation policy")
    seen = set()
    rows = []
    for row in value["units"]:
        if type(row) is not dict or set(row) != {"unit", "dependency", "maintenance"}:
            raise ValueError("Invalid investigation target")
        unit = services.valid_unit(row["unit"])
        dependency = row["dependency"]
        if dependency is not None:
            services.valid_unit(dependency)
        if unit in seen or unit == dependency or row["maintenance"] not in ("yes", "no", "unknown"):
            raise ValueError("Invalid investigation enrollment")
        seen.add(unit)
        rows.append((unit, row["maintenance"], dependency))
    return value["mode"], tuple(rows)


def read_policy():
    return validate_policy(native.read_snapshot_data(POLICY, limit=8192))


def run_cycle():
    if os.geteuid() == 0:
        raise ValueError("Investigation cycle requires ordinary user")
    policy = read_policy()

    def current():
        try:
            return read_policy() == policy
        except worker.REFUSALS:
            return False

    result = {"status": "observed", "units": [], "investigation": None,
              "execution_authorized": False, "incident_closure_authorized": False}
    with worker.worker_lock(STATE, lock_name=CYCLE_LOCK) as acquired:
        if not acquired:
            return {**result, "status": "cycle_busy"}
        eligible = []
        # Record all observations first; inference cannot delay these polls.
        for unit, maintenance, dependency in policy[1]:
            if not current():
                return {**result, "status": "policy_changed"}
            try:
                report = worker.run_once(STATE, unit, maintenance, dependency)
                result["units"].append({"unit": unit, "status": report["status"],
                                        "incident_id": report.get("incident_id")})
                if report["status"] == "eligible_unreserved":
                    eligible.append((unit, maintenance, dependency))
            except worker.REFUSALS:
                result["units"].append({"unit": unit, "status": "observation_refused",
                                        "incident_id": None})
        if not current():
            return {**result, "status": "policy_changed"}
        if policy[0] == "off" or not eligible:
            return result
        # Do not probe a broker while an unresolved reservation exists,
        # even when its original unit has since been removed from policy.
        if ledger.pending_reservation(STATE):
            return {**result, "status": "pending_reconciliation"}
        unit, maintenance, dependency = eligible[0]
        runtime = broker.BrokerRuntime(SOCKET, "direct", managed=True)
        report = worker.run_once(STATE, unit, maintenance, dependency, runtime,
                                 policy_current=current)
        result["investigation"] = {"unit": unit, "status": report["status"],
                                   "incident_id": report.get("incident_id")}
        if not current():
            result["status"] = "policy_changed"
        return result


def main():
    if len(sys.argv) != 1:
        print("ERROR: no caller-selected investigation arguments", file=sys.stderr)
        return 1
    os.umask(0o077)
    try:
        report = run_cycle()
    except worker.REFUSALS:
        print("ERROR: investigation cycle refused", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    investigation = report["investigation"] or {}
    return int(report["status"] != "observed"
               or any(row["status"] in ("observation_refused", "worker_busy") for row in report["units"])
               or investigation.get("status") in ("inference_pending_reconciliation",
                   "runtime_not_ready", "policy_changed", "worker_busy"))


if __name__ == "__main__":
    sys.exit(main())
