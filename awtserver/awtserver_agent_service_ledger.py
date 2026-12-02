"""Private service-incident ledger and one-shot inference reservation.

The trusted local runtime owns this interface; no remote input, shell, model
execution, repair, or automatic retry. Separate from the SnapRAID ledger.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

import awtserver_agent_diagnostics as diag
import awtserver_agent_incidents as storage
import awtserver_agent_services as services

DB_NAME = "service-incidents.sqlite3"
APP_ID = 0x41575453
VERSION = 1
MAX_DB_BYTES = 16 * 1024 * 1024
MAX_RESULT = 16384
SCHEMA = """CREATE TABLE episodes (
    incident_id TEXT PRIMARY KEY NOT NULL,
    unit TEXT NOT NULL,
    dependency_unit TEXT,
    first_seen INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    active_seen INTEGER,
    first_report TEXT NOT NULL,
    last_report TEXT NOT NULL,
    claim_id TEXT UNIQUE,
    claim_evidence TEXT,
    claim_at INTEGER,
    outcome TEXT,
    completed_at INTEGER
)"""
INDEX = """CREATE UNIQUE INDEX one_open_episode ON episodes(unit)
           WHERE active_seen IS NULL"""


@contextmanager
def transaction(directory, *, create=True):
    directory = storage._private_directory(directory)
    # Serialize database initialization and transactions, not inference.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / DB_NAME
        if create:
            try:
                new = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(new)
                os.fsync(fd)
        storage._private_file(path)
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = directory / (DB_NAME + suffix)
            if os.path.lexists(sidecar):
                storage._private_file(sidecar)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            try:
                identity = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                objects = db.execute("SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
                if create and not identity and not version and not objects:
                    db.execute(SCHEMA)
                    db.execute(INDEX)
                    db.execute(f"PRAGMA application_id={APP_ID}")
                    db.execute(f"PRAGMA user_version={VERSION}")
                elif (identity, version) != (APP_ID, VERSION) or [tuple(x) for x in objects] != [
                        ("table", "episodes", SCHEMA), ("index", "one_open_episode", INDEX)]:
                    raise ValueError("Unexpected service ledger identity or schema")
                pages = MAX_DB_BYTES // db.execute("PRAGMA page_size").fetchone()[0]
                if db.execute("PRAGMA page_count").fetchone()[0] > pages:
                    raise ValueError("Service ledger storage limit")
                db.execute(f"PRAGMA max_page_count={pages}")
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
    finally:
        os.close(fd)


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def poll(directory, unit, maintenance="unknown", dependency=None, *, reserve=False):
    """Observe under a short ledger transaction, then optionally reserve once.

    An active observation ends the failed-unit episode, not the underlying
    application incident. Unknown/inactive observations never end an episode.
    A pending reservation globally blocks new reservations, even after reboot.
    """
    with transaction(directory) as db:
        report = services.observe(unit, maintenance, dependency)
        now = int(time.time())
        row = db.execute("SELECT * FROM episodes WHERE unit=? AND active_seen IS NULL",
                         (unit,)).fetchone()
        result = {"observation": report, "incident_id": None, "reservation": None,
                  "status": "no_failed_unit_episode", "incident_closure_authorized": False,
                  "execution_authorized": False}
        if row is not None and row["dependency_unit"] != dependency:
            raise ValueError("Dependency selection changed during open episode")
        if row is not None and now < row["last_seen"]:
            raise ValueError("Clock moved backward; preserve episode")
        if row is None and report["unit_state"] != "failed":
            return result
        if row is None:
            incident = uuid.uuid4().hex
            payload = encode(report)
            db.execute("INSERT INTO episodes (incident_id,unit,dependency_unit,first_seen,last_seen,first_report,last_report) "
                       "VALUES (?,?,?,?,?,?,?)", (incident, unit, dependency, now, now, payload, payload))
            row = db.execute("SELECT * FROM episodes WHERE incident_id=?", (incident,)).fetchone()
            result["new_episode"] = True
        else:
            incident = row["incident_id"]
            result["new_episode"] = False
            db.execute("UPDATE episodes SET last_seen=?,last_report=? WHERE incident_id=?",
                       (now, encode(report), incident))
        result["incident_id"] = incident
        if report["unit_state"] == "active" and report["unit_result"] == "success":
            db.execute("UPDATE episodes SET active_seen=? WHERE incident_id=?", (now, incident))
            result["status"] = "unit_active_observed_not_recovery_verified"
            return result
        if row["claim_id"] is not None:
            result["status"] = "already_reserved" if row["outcome"] is None else "already_investigated"
            return result
        if not report["inference_eligible"]:
            result["status"] = "review_without_inference"
            return result
        result["status"] = "eligible_unreserved"
        if not reserve:
            return result
        if db.execute("SELECT 1 FROM episodes WHERE claim_id IS NOT NULL AND outcome IS NULL LIMIT 1").fetchone():
            result["status"] = "another_inference_reserved"
            return result
        evidence = diag.validate(report["diagnostic_evidence"], now)
        claim = uuid.uuid4().hex
        db.execute("UPDATE episodes SET claim_id=?,claim_evidence=?,claim_at=? WHERE incident_id=?",
                   (claim, encode(evidence), now, incident))
        result["status"] = "reserved"
        result["reservation"] = {"claim_id": claim, "evidence": evidence}
        return result


def pending_reservation(directory):
    """An unresolved claim blocks new inference even after re-enrollment."""
    with transaction(directory) as db:
        return db.execute("SELECT 1 FROM episodes WHERE claim_id IS NOT NULL AND outcome IS NULL LIMIT 1").fetchone() is not None


def result_summary(value, evidence):
    """Accept only the exact bounded diagnostic result from the local client.

    Reconstruct valid option mappings; retain no raw text or supplied authority.
    """
    if type(value) is not dict:
        raise ValueError("Unexpected diagnostic result")
    if (value.get("observations") != evidence or value.get("decision") != "escalate"
            or value.get("execution_authorized") is not False
            or value.get("diagnostic_execution_authorized") is not False
            or value.get("model_mode") not in ("direct", "thinking")):
        raise ValueError("Result does not match reservation")
    if value.get("model_status") == "unavailable_or_invalid" and value.get("advice") is None:
        return {"status": "model_unavailable_or_invalid"}
    if value.get("model_status") != "advisory_only":
        raise ValueError("Unexpected model status")
    advice = value.get("advice")
    choices = diag.candidates(evidence)
    for h, item in choices.items():
        for check in item["checks"]:
            expected = {"hypothesis": h, "evidence_refs": list(item["refs"]), "next_check": check,
                        "next_check_description": diag.CHECKS[check], "confirmed": False}
            if type(advice) is dict and advice == expected and advice.get("confirmed") is False:
                return {"status": "advisory_only", "advice": expected, "mode": value["model_mode"]}
    raise ValueError("Unsupported diagnostic advice")


def complete(directory, claim_id, value=None, *, interrupted=False):
    """Called only by the local runtime owner after its worker has stopped.

    Interruption is a terminal outcome, not permission to retry. No timeout
    alone releases a reservation, since a worker might still be running.
    """
    if type(claim_id) is not str or len(claim_id) != 32 or any(c not in "0123456789abcdef" for c in claim_id):
        raise ValueError("Invalid claim ID")
    with transaction(directory) as db:
        row = db.execute("SELECT * FROM episodes WHERE claim_id=?", (claim_id,)).fetchone()
        if row is None or row["outcome"] is not None:
            raise ValueError("Unknown or completed reservation")
        now = int(time.time())
        if now < row["claim_at"]:
            raise ValueError("Clock moved backward")
        if interrupted:
            if value is not None:
                raise ValueError("Interruption cannot include advice")
            summary = {"status": "interrupted"}
        else:
            evidence = diag.parse(row["claim_evidence"])
            # Do not accept old evidence as a current recommendation.
            diag.validate(evidence, now)
            summary = result_summary(value, evidence)
            latest = diag.parse(row["last_report"])
            current = latest.get("diagnostic_evidence")
            if (row["active_seen"] is not None or latest.get("inference_eligible") is not True
                    or type(current) is not dict or
                    {k: v for k, v in current.items() if k != "observed_at_epoch"} !=
                    {k: v for k, v in evidence.items() if k != "observed_at_epoch"}):
                summary = {"status": "superseded_by_observation"}
        db.execute("UPDATE episodes SET outcome=?,completed_at=? WHERE claim_id=?",
                   (encode(summary), now, claim_id))
        return {"incident_id": row["incident_id"], "outcome": summary,
                "execution_authorized": False, "incident_closure_authorized": False}


def export_history(directory):
    """Local owner projection; no publication, no arbitrary text or claim IDs."""
    import awtserver_agent_readonly as readonly
    with transaction(directory, create=False) as db:
        now = int(time.time())
        rows = db.execute("SELECT * FROM episodes ORDER BY last_seen DESC,incident_id LIMIT ?",
                          (readonly.HISTORY_LIMIT + 1,)).fetchall()
        entries = []
        for row in rows[:readonly.HISTORY_LIMIT]:
            latest = diag.parse(row["last_report"])
            if (latest.get("unit") != row["unit"] or latest.get("dependency_unit") != row["dependency_unit"]
                    or latest.get("execution_authorized") is not False
                    or latest.get("application_health_verified") is not False):
                raise ValueError("Unexpected historical report")
            evidence = None
            advice = None
            status = "not_reserved"
            if row["claim_id"] is not None:
                evidence = diag.parse(row["claim_evidence"])
                status = "pending_reconciliation"
                if row["outcome"] is not None:
                    outcome = diag.parse(row["outcome"])
                    status = outcome["status"]
                    if status == "advisory_only":
                        summary = result_summary(dict(observations=evidence, decision="escalate",
                            execution_authorized=False, diagnostic_execution_authorized=False,
                            model_mode=outcome["mode"], model_status="advisory_only",
                            advice=outcome["advice"]), evidence)
                        if outcome != summary:
                            raise ValueError("Unexpected historical outcome")
                        advice = {"hypothesis": summary["advice"]["hypothesis"],
                                  "next_check": summary["advice"]["next_check"], "mode": summary["mode"]}
                    elif status not in ("interrupted", "superseded_by_observation", "model_unavailable_or_invalid") or set(outcome) != {"status"}:
                        raise ValueError("Unexpected historical outcome")
            elif any(row[key] is not None for key in ("claim_evidence", "claim_at", "outcome", "completed_at")):
                raise ValueError("Unexpected claim state")
            entries.append({**{k: row[k] for k in ("incident_id", "unit", "dependency_unit",
                "first_seen", "last_seen", "active_seen", "completed_at")},
                "latest_state": latest["unit_state"], "latest_result": latest["unit_result"],
                "investigation": status, "claim_evidence": evidence, "advice": advice})
        return readonly.validate_history(dict(schema_version=1, captured_at_epoch=now,
            entries=entries, more=len(rows) > readonly.HISTORY_LIMIT), "service")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("poll")
    check.add_argument("--state-dir", type=Path, required=True)
    check.add_argument("unit")
    check.add_argument("--dependency")
    check.add_argument("--maintenance", choices=("yes", "no", "unknown"), default="unknown")
    check.add_argument("--reserve", action="store_true",
                       help="Reserve once for an operator-owned inference worker")
    export = sub.add_parser("export-history")
    export.add_argument("--state-dir", type=Path, required=True)
    finish = sub.add_parser("complete")
    finish.add_argument("--state-dir", type=Path, required=True)
    finish.add_argument("claim_id")
    finish.add_argument("--interrupted", action="store_true",
                        help="Use only after verifying the worker has stopped")
    args = parser.parse_args(argv)
    try:
        if args.command == "poll":
            result = poll(args.state_dir, args.unit, args.maintenance, args.dependency, reserve=args.reserve)
        elif args.command == "export-history":
            result = export_history(args.state_dir)
        else:
            value = None
            if not args.interrupted:
                raw = sys.stdin.buffer.read(MAX_RESULT + 1)
                if len(raw) > MAX_RESULT:
                    raise ValueError("Oversized diagnostic result")
                value = diag.parse(raw)
            result = complete(args.state_dir, args.claim_id, value, interrupted=args.interrupted)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError):
        print("ERROR: service incident ledger or evidence refused", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
