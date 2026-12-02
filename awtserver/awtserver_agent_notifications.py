"""Private local notification outbox, initially for advisory AIO schedule checks.

No remote tool, scheduler, inference or repair authority. Delivery is separate.
Poll only when the operator explicitly enables this independent capability.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
import uuid

import awtserver_agent_incidents as incidents
import awtserver_agent_native_status as native
import awtserver_agent_readonly as readonly

DB_NAME = "notifications.sqlite3"
APP_ID = 0x4157544E
VERSION = 3
MAX_DB_BYTES = 4 * 1024 * 1024
MAX_EVENTS = 1024
LIST_LIMIT = 50
FAILURE = 1
OVERDUE = 2
EVIDENCE = 4
V1_SCHEMA = (
    """CREATE TABLE checkpoint (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        last_seen INTEGER NOT NULL, active_mask INTEGER NOT NULL
    )""",
    """CREATE TABLE outbox (
        event_id TEXT PRIMARY KEY NOT NULL,
        observed_at INTEGER NOT NULL,
        kind TEXT NOT NULL,
        due_epoch INTEGER,
        deadline_epoch INTEGER
    )""",
 )
DELIVERY_SCHEMA = """CREATE TABLE delivery (
        event_id TEXT PRIMARY KEY NOT NULL REFERENCES outbox(event_id),
        attempted_at INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('submitting','submitted','uncertain')),
        finished_at INTEGER
    )"""
V2_SCHEMA = V1_SCHEMA + (DELIVERY_SCHEMA,)
HEALTH_SCHEMA = (
    """CREATE TABLE health_checkpoint (
        target TEXT PRIMARY KEY NOT NULL,
        last_seen INTEGER NOT NULL,
        active_mask INTEGER NOT NULL
    )""",
    """CREATE TABLE health_event (
        event_id TEXT PRIMARY KEY NOT NULL REFERENCES outbox(event_id),
        target TEXT NOT NULL
    )""",
)
SCHEMA = V2_SCHEMA + HEALTH_SCHEMA
HEALTH_KINDS = {
    "root_capacity": (1, "Root filesystem capacity pressure reported.", "Review available storage and retained data."),
    "root_inodes": (2, "Root filesystem inode pressure reported.", "Review inode consumption before any cleanup."),
    "root_read_only": (4, "Root filesystem reported read-only.", "Investigate storage integrity; do not attempt automatic repair."),
    "root_unavailable": (8, "Root filesystem observation unavailable.", "Review filesystem identity and observation access."),
    "unit_failed": (1, "Selected systemd service reported failed.", "Review service failure and dependencies."),
    "unit_unavailable": (2, "Selected systemd service observation unavailable.", "Review service identity and observation access."),
    "systemd_unavailable": (1, "Selected systemd service list observation unavailable.", "Review local selection and system bus access."),
}
# Docker checkpoint targets are namespaced, not systemd unit names.
HEALTH_KINDS.update({
    "docker_failed": (1, "Expected-running container repeatedly reported exited, dead, restarting or not launched.", "Review container state; no recovery attempted."),
    "docker_unhealthy": (2, "Running container repeatedly reported unhealthy.", "Review its healthcheck and dependencies; no recovery attempted."),
    "docker_missing": (4, "Expected container absent from repeated fresh snapshots.", "Review observation enrollment or container identity; absence is not proof of failure."),
    "docker_unavailable": (1, "Docker snapshot unavailable or stale.", "Review the observer and selection; container failures are not established."),
})
HEALTH_KINDS.update({
    "resource_cpu": (1, "Aggregate CPU busy time reached 90% in three spaced samples.", "Review host load and active jobs; no repair attempted."),
    "resource_ram": (1, "Available RAM was at or below 10% in three spaced samples.", "Review memory pressure; no repair attempted."),
    "resource_swap": (1, "Swap occupancy reached 80% in three spaced samples.", "Review swap occupancy and memory pressure; no repair attempted."),
    "resource_unavailable": (1, "One or more aggregate resource observations unavailable.", "Review observation access; pressure is not established."),
})
RESOURCE_THRESHOLDS = {"cpu": (90, 80), "ram": (90, 80), "swap": (80, 65)}
DOCKER_INPUT = Path("/var/lib/awtserver-notify-input/docker.json")
MAX_HEALTH_TARGETS = 1024
RETENTION_AGE = 30 * 86400
KINDS = {
    "failure_or_warning": (FAILURE,
        "SnapRAID AIO reported a failure or warning in the declared window.",
        "Review the recorded job outcome and protection state."),
    "overdue_completion": (OVERDUE,
        "No SnapRAID AIO completion was reported by the declared deadline.",
        "Check whether the job ran, is still running, or its log is incomplete."),
    "evidence_unavailable": (EVIDENCE,
        "SnapRAID AIO schedule or log evidence is unavailable or incomplete.",
        "Review the configured schedule and observation source."),
}


@contextmanager
def transaction(directory, *, create, upgrade=False):
    directory = incidents._private_directory(directory)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = directory / DB_NAME
        if create:
            try:
                new = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                              os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(new)
                os.fsync(fd)
        incidents._private_file(path)
        if path.stat().st_size > MAX_DB_BYTES:
            raise ValueError("Notification ledger size limit")
        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = directory / (DB_NAME + suffix)
            if os.path.lexists(sidecar):
                incidents._private_file(sidecar)
                if suffix != "-journal" or sidecar.stat().st_size > 2 * MAX_DB_BYTES:
                    raise ValueError("Unexpected notification ledger sidecar")
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
                raise ValueError("Unexpected notification journal mode")
            db.execute("BEGIN IMMEDIATE")
            try:
                ident = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                objects = db.execute("SELECT sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
                if create and not ident and not version and not objects:
                    for statement in SCHEMA:
                        db.execute(statement)
                    db.execute(f"PRAGMA application_id={APP_ID}")
                    db.execute(f"PRAGMA user_version={VERSION}")
                elif (ident, version) == (APP_ID, 1) and sorted(row[0] for row in objects) == sorted(V1_SCHEMA):
                    if upgrade:
                        db.execute(DELIVERY_SCHEMA)
                        for statement in HEALTH_SCHEMA:
                            db.execute(statement)
                        db.execute(f"PRAGMA user_version={VERSION}")
                elif (ident, version) == (APP_ID, 2) and sorted(row[0] for row in objects) == sorted(V2_SCHEMA):
                    if upgrade:
                        for statement in HEALTH_SCHEMA:
                            db.execute(statement)
                        db.execute(f"PRAGMA user_version={VERSION}")
                elif ((ident, version) != (APP_ID, VERSION)
                      or sorted(row[0] for row in objects) != sorted(SCHEMA)):
                    raise ValueError("Unexpected notification ledger identity or schema")
                pages = MAX_DB_BYTES // db.execute("PRAGMA page_size").fetchone()[0]
                if db.execute("PRAGMA page_count").fetchone()[0] > pages:
                    raise ValueError("Notification ledger storage limit")
                db.execute(f"PRAGMA max_page_count={pages}")
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise
    finally:
        os.close(fd)


def finding(report, now):
    """Reduce trusted local collector output to a fixed notification kind.

    No supplied message, model advice, or authority is accepted.
    """
    if (type(report) is not dict or report.get("source") != "declared_daily_aio_schedule"
            or not native.integer(report.get("observed_at_epoch"), 1, native.MAX_EPOCH)
            or not 0 <= now - report["observed_at_epoch"] <= 30
            or any(report.get(key) is not False for key in (
                "native_success_verified", "execution_authorized", "incident_closure_authorized"))):
        raise ValueError("Invalid notification observation")
    state = report.get("window_state")
    observed = report.get("observation_state")
    expected = {
        "failure_or_warning_reported_in_window": ("review_required", "failure_or_warning"),
        "overdue_no_reported_completion": ("review_required", "overdue_completion"),
        "completion_reported_in_window": ("completion_reported_only", None),
        "awaiting_reported_completion": ("inconclusive", None),
        "incomplete_log_evidence": ("inconclusive", "evidence_unavailable"),
        "log_unavailable": ("source_unavailable", "evidence_unavailable"),
        "schedule_or_evidence_unavailable": ("source_unavailable", "evidence_unavailable"),
    }
    if type(state) is not str or state not in expected or observed != expected[state][0]:
        raise ValueError("Unexpected notification observation state")
    due, deadline = report.get("due_epoch"), report.get("deadline_epoch")
    if state == "schedule_or_evidence_unavailable":
        if due is not None or deadline is not None:
            raise ValueError("Unverified window")
    elif (not native.integer(due, 1, now)
          or not native.integer(deadline, due + 60, due + 20 * 3600)
          or (state == "overdue_no_reported_completion" and now < deadline)
          or (state == "awaiting_reported_completion" and report["observed_at_epoch"] >= deadline)):
        raise ValueError("Invalid notification window")
    return state, expected[state][1], due, deadline


def poll_aio(directory):
    """Atomically record alert and deduplication checkpoint from a fresh poll."""
    with transaction(directory, create=True) as db:
        report = readonly.backup_status.observe_schedule(readonly.observe_snapraid)
        now = int(time.time())
        state, kind, due, deadline = finding(report, now)
        old = db.execute("SELECT * FROM checkpoint WHERE singleton=1").fetchone()
        mask = 0 if old is None else old["active_mask"]
        if not native.integer(mask, 0, 7) or (old is not None and now < old["last_seen"]):
            raise ValueError("Notification checkpoint invalid or clock regressed")
        # Completion clears only the notification suppression episode, never
        # incident history or proof of backup recovery. Unknown/awaiting data
        # cannot clear an outstanding backup symptom.
        if state == "completion_reported_in_window":
            mask = 0
        elif state in ("failure_or_warning_reported_in_window",
                        "overdue_no_reported_completion", "awaiting_reported_completion"):
            mask &= ~EVIDENCE
        event_id = None
        if kind is not None:
            bit = KINDS[kind][0]
            if not mask & bit:
                if db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] >= MAX_EVENTS:
                    raise ValueError("Notification outbox full; preserve pending alerts")
                event_id = uuid.uuid4().hex
                db.execute("INSERT INTO outbox VALUES (?,?,?,?,?)",
                           (event_id, report["observed_at_epoch"], kind, due, deadline))
                mask |= bit
        db.execute("INSERT INTO checkpoint VALUES (1,?,?) ON CONFLICT(singleton) "
                   "DO UPDATE SET last_seen=excluded.last_seen, active_mask=excluded.active_mask",
                   (now, mask))
        return {"window_state": state, "queued_event_id": event_id,
                "pending_count": pending_count(db),
                "delivery_attempted": False, "execution_authorized": False,
                "incident_closure_authorized": False}


def pending_count(db):
    if db.execute("PRAGMA user_version").fetchone()[0] == 1:
        return db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
    return db.execute("SELECT COUNT(*) FROM outbox WHERE event_id NOT IN (SELECT event_id FROM delivery)").fetchone()[0]


def project_event(row, *, db=None):
    if (row["kind"] not in KINDS and row["kind"] not in HEALTH_KINDS or
            type(row["event_id"]) is not str or len(row["event_id"]) != 32
            or any(c not in "0123456789abcdef" for c in row["event_id"])
            or not native.integer(row["observed_at"], 1, native.MAX_EPOCH)):
        raise ValueError("Invalid queued event")
    due, deadline = row["due_epoch"], row["deadline_epoch"]
    if row["kind"] in HEALTH_KINDS:
        if db is None or due is not None or deadline is not None:
            raise ValueError("Invalid health event metadata")
        meta = db.execute("SELECT target FROM health_event WHERE event_id=?", (row["event_id"],)).fetchone()
        if meta is None:
            raise ValueError("Missing health event target")
        target = meta[0]
        validate_health_target(target, row["kind"])
        _, summary, next_step = HEALTH_KINDS[row["kind"]]
        return {**dict(row), "target": target, "summary": summary, "next_step": next_step,
                "delivery_state": "pending", "application_health_verified": False}
    if not (due is None and deadline is None and row["kind"] == "evidence_unavailable") and (
            not native.integer(due, 1, row["observed_at"])
            or not native.integer(deadline, due + 60, due + 20 * 3600)):
        raise ValueError("Invalid queued window")
    _, summary, next_step = KINDS[row["kind"]]
    return {**dict(row), "summary": summary, "next_step": next_step,
            "native_success_verified": False, "delivery_state": "pending"}


def list_pending(directory):
    # Listing does not claim or deliver. Historical events are not current facts.
    with transaction(directory, create=False) as db:
        total = db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
        if total > MAX_EVENTS:
            raise ValueError("Notification outbox exceeds limit")
        count = pending_count(db)
        if db.execute("PRAGMA user_version").fetchone()[0] == 1:
            rows = db.execute("SELECT * FROM outbox ORDER BY rowid LIMIT ?", (LIST_LIMIT,)).fetchall()
            states = {}
        else:
            rows = db.execute("SELECT * FROM outbox WHERE event_id NOT IN (SELECT event_id FROM delivery) "
                              "ORDER BY rowid LIMIT ?", (LIST_LIMIT,)).fetchall()
            states = dict(db.execute("SELECT state,COUNT(*) FROM delivery GROUP BY state"))
        events = [project_event(row, db=db) for row in rows]
        return {"pending_count": count, "events": events, "more_pending": count > len(events),
                "submission_counts": states, "delivery_attempted": False,
                "execution_authorized": False, "incident_closure_authorized": False}

def _history_event(db, row, now):
    """Project only registered event fields and validated delivery metadata."""
    event = project_event(row, db=db)
    if event["observed_at"] > now:
        raise ValueError("Future notification observation")
    state = db.execute("SELECT attempted_at,state,finished_at FROM delivery WHERE event_id=?",
                       (event["event_id"],)).fetchone()
    if state is not None:
        attempted, outcome, finished = state
        if (not native.integer(attempted, event["observed_at"], now)
                or outcome not in ("submitting", "submitted", "uncertain")
                or (outcome == "submitting" and finished is not None)
                or (outcome != "submitting" and not native.integer(finished, attempted, now))):
            raise ValueError("Invalid notification delivery metadata")
        event.update(delivery_state=outcome, attempted_at=attempted, finished_at=finished)
    if event["kind"] in HEALTH_KINDS:
        target = event["target"]
        checkpoint = db.execute("SELECT last_seen,active_mask FROM health_checkpoint WHERE target=?",
                                (target,)).fetchone()
        bit = HEALTH_KINDS[event["kind"]][0]
        ceiling = (63 if target.startswith("docker:") else 15 if target == "root"
                   else 7 if target.startswith("resource:")
                   else 1 if target in ("@docker", "@systemd", "@resources") else 3)
    else:
        checkpoint = db.execute("SELECT last_seen,active_mask FROM checkpoint WHERE singleton=1").fetchone()
        bit = KINDS[event["kind"]][0]
        ceiling = 7
    if (checkpoint is None or not native.integer(checkpoint[0], event["observed_at"], now)
            or not native.integer(checkpoint[1], 0, ceiling)):
        raise ValueError("Invalid notification checkpoint")
    # This bit is target/symptom suppression, NOT closure of this event,
    # current health, or proof that the original incident is resolved.
    event["target_symptom_suppressed"] = bool(checkpoint[1] & bit)
    return event


def _history_limits(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != VERSION:
        raise ValueError("History requires current outbox schema; use an enrolled poll to upgrade")
    total = db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0]
    targets = db.execute("SELECT COUNT(*) FROM health_checkpoint").fetchone()[0]
    if total > MAX_EVENTS or targets > MAX_HEALTH_TARGETS:
        raise ValueError("Notification ledger exceeds limits")
    return total, targets


def history(directory):
    """Bounded local view of recent historical symptoms, never a remote tool."""
    with transaction(directory, create=False) as db:
        total, targets = _history_limits(db)
        now = int(time.time())
        if not native.integer(now, 1, native.MAX_EPOCH):
            raise ValueError("Invalid notification clock")
        rows = db.execute("SELECT * FROM outbox ORDER BY rowid DESC LIMIT ?", (LIST_LIMIT,)).fetchall()
        return {"events": [_history_event(db, row, now) for row in rows],
                "retained_event_count": total, "event_limit": MAX_EVENTS,
                "health_checkpoint_count": targets, "health_checkpoint_limit": MAX_HEALTH_TARGETS,
                "pending_count": pending_count(db), "more_history": total > len(rows),
                "submission_counts": dict(db.execute("SELECT state,COUNT(*) FROM delivery GROUP BY state")),
                "delivery_verified": False, "execution_authorized": False,
                "incident_closure_authorized": False}


def export_history(directory):
    """Local owner projection for optional independently published history."""
    with transaction(directory, create=False) as db:
        total, _ = _history_limits(db)
        now = int(time.time())
        rows = db.execute("SELECT * FROM outbox ORDER BY rowid DESC LIMIT ?", (readonly.HISTORY_LIMIT,)).fetchall()
        entries = []
        for row in rows:
            event = _history_event(db, row, now)
            entries.append({**{k: event[k] for k in ("event_id", "kind", "observed_at", "delivery_state")},
                            "target": event.get("target")})
        return readonly.validate_history(dict(schema_version=1, captured_at_epoch=now,
            entries=entries, more=total > len(entries)), "alerts")


def _retention_plan(db, now):
    total, _ = _history_limits(db)
    if not native.integer(now, 1, native.MAX_EPOCH):
        raise ValueError("Invalid notification clock")
    latest = db.execute("SELECT MAX(attempted_at) FROM delivery").fetchone()[0]
    candidates = []
    # Validate every retained event before considering any removal. In
    # particular an ambiguous or interrupted attempt must never be purged.
    for row in db.execute("SELECT * FROM outbox ORDER BY rowid").fetchall():
        event = _history_event(db, row, now)
        if (event["delivery_state"] == "submitted"
                and not event["target_symptom_suppressed"]
                and event["attempted_at"] != latest
                and now - event["finished_at"] >= RETENTION_AGE
                and len(candidates) < LIST_LIMIT):
            candidates.append({"event_id": event["event_id"], "kind": event["kind"],
                               "observed_at": event["observed_at"], "attempted_at": event["attempted_at"],
                               "finished_at": event["finished_at"],
                               "target": event.get("target")})
    digest = hashlib.sha256(json.dumps(candidates, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
    return {"candidates": candidates, "plan_sha256": digest, "retained_event_count": total,
            "minimum_age_seconds": RETENTION_AGE, "removed_count": 0,
            "execution_authorized": False, "incident_closure_authorized": False}


def retention_preview(directory):
    with transaction(directory, create=False) as db:
        return _retention_plan(db, int(time.time()))


def retention_apply(directory, digest):
    """Explicit local maintenance only; recheck exact preview under the lock."""
    if (type(digest) is not str or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)):
        raise ValueError("Expected exact retention preview SHA256")
    with transaction(directory, create=False) as db:
        plan = _retention_plan(db, int(time.time()))
        if digest != plan["plan_sha256"]:
            raise ValueError("Retention plan changed; review a new preview")
        for item in plan["candidates"]:
            identity = item["event_id"]
            db.execute("DELETE FROM health_event WHERE event_id=?", (identity,))
            db.execute("DELETE FROM delivery WHERE event_id=?", (identity,))
            db.execute("DELETE FROM outbox WHERE event_id=?", (identity,))
        count = len(plan["candidates"])
        # Deduplication checkpoints and newest attempt remain unchanged.
        return {"plan_sha256": digest, "removed_count": count,
                "retained_event_count": plan["retained_event_count"] - count,
                "execution_authorized": False, "incident_closure_authorized": False}


def validate_health_target(target, kind):
    if kind.startswith("root_"):
        if target != "root":
            raise ValueError("Invalid root target")
    elif kind == "systemd_unavailable":
        if target != "@systemd":
            raise ValueError("Invalid systemd source")
    elif kind in ("unit_failed", "unit_unavailable"):
        readonly.systemd_status.services.valid_unit(target)
    elif kind == "docker_unavailable":
        if target != "@docker":
            raise ValueError("Invalid Docker source")
    elif kind == "resource_unavailable":
        if target != "@resources":
            raise ValueError("Invalid resource source")
    elif kind in ("resource_cpu", "resource_ram", "resource_swap"):
        if target != "resource:" + kind[9:]:
            raise ValueError("Invalid resource target")
    elif kind in ("docker_failed", "docker_unhealthy", "docker_missing"):
        if (type(target) is not str or not target.startswith("docker:")
                or not readonly.docker_status.valid_name(target[7:])):
            raise ValueError("Invalid Docker target")
    else:
        raise ValueError("Unknown health event kind")


def enqueue_health(db, target, kinds, clear, now, stamp, max_mask):
    """Update one target atomically with its new fixed alert events."""
    row = db.execute("SELECT * FROM health_checkpoint WHERE target=?", (target,)).fetchone()
    mask = row["active_mask"] if row is not None else 0
    if (not native.integer(mask, 0, max_mask)
            or (row is not None and (now < row["last_seen"] or stamp < row["last_seen"]))):
        raise ValueError("Health checkpoint invalid or observation regressed")
    if row is None and not kinds:
        return []
    if row is None and db.execute("SELECT COUNT(*) FROM health_checkpoint").fetchone()[0] >= MAX_HEALTH_TARGETS:
        raise ValueError("Health checkpoint limit")
    mask &= ~clear
    events = []
    for kind in kinds:
        validate_health_target(target, kind)
        bit = HEALTH_KINDS[kind][0]
        if mask & bit:
            continue
        if db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] >= MAX_EVENTS:
            raise ValueError("Notification outbox full; preserve evidence")
        event = uuid.uuid4().hex
        db.execute("INSERT INTO outbox VALUES (?,?,?,NULL,NULL)", (event, stamp, kind))
        db.execute("INSERT INTO health_event VALUES (?,?)", (event, target))
        mask |= bit
        events.append(event)
    db.execute("INSERT INTO health_checkpoint VALUES (?,?,?) ON CONFLICT(target) "
               "DO UPDATE SET last_seen=excluded.last_seen, active_mask=excluded.active_mask",
               (target, stamp, mask))
    return events


def health_stamp(report, source, now):
    if (type(report) is not dict or report.get("source") != source
            or not native.integer(report.get("observed_at_epoch"), 1, native.MAX_EPOCH)
            or not 0 <= now - report["observed_at_epoch"] <= 30
            or any(report.get(key) is not False for key in
                   ("execution_authorized", "incident_closure_authorized"))):
        raise ValueError("Invalid health observation")
    return report["observed_at_epoch"]


def poll_root(directory, *, capacity_only=False):
    with transaction(directory, create=True, upgrade=True) as db:
        # The production sender has a read-only mount namespace. Its mount
        # protection is not evidence of a read-only host filesystem.
        report = (readonly.observe_root_storage() if capacity_only
                  else readonly.storage.observe_current_root())
        now = int(time.time())
        stamp = health_stamp(report, "current_namespace_root", now)
        if report.get("enrolled_policy") is not False or report.get("identity_scope") != "current_mount_namespace":
            raise ValueError("Invalid advisory root scope")
        if report["observation_state"] == "source_unavailable":
            kinds, clear = ["root_unavailable"], 0
        elif report["observation_state"] == "capacity_observed":
            pressure = report["pressure"]
            state = report["pressure_state"]
            if (type(pressure) is not list or any(type(x) is not str or x not in
                    ("capacity", "inodes", "read_only") for x in pressure)
                    or len(set(pressure)) != len(pressure)
                    or state not in ("pressure", "below_recovery_threshold", "between_thresholds")
                    or bool(pressure) != (state == "pressure")
                    or report.get("preview_threshold_percent") != 85
                    or report.get("preview_recovery_percent") != 80):
                raise ValueError("Invalid root pressure state")
            kinds = ["root_" + item for item in pressure]
            # Preserve individual pressure symptoms until below the recovery
            # threshold; a read-only report never rearms a pressure symptom.
            clear = 15 if state == "below_recovery_threshold" else 8
        else:
            raise ValueError("Unknown root observation")
        events = enqueue_health(db, "root", kinds, clear, now, stamp, 15)
        return health_result(db, events)


def poll_systemd(directory):
    with transaction(directory, create=True, upgrade=True) as db:
        report = readonly.systemd_status.observe_status()
        now = int(time.time())
        stamp = health_stamp(report, "selected_systemd_units", now)
        if report.get("application_health_verified") is not False:
            raise ValueError("Unexpected application health authority")
        rows = report.get("units")
        if rows is None:
            if report.get("observation_state") != "source_unavailable":
                raise ValueError("Missing selected units")
            events = enqueue_health(db, "@systemd", ["systemd_unavailable"], 0, now, stamp, 1)
            return {**health_result(db, events), "coverage_complete": False}
        if type(rows) is not list or not 1 <= len(rows) <= readonly.systemd_status.MAX_UNITS:
            raise ValueError("Invalid unit observations")
        seen = set()
        events = []
        # A valid selection rearms only the source-level unavailable alert.
        events.extend(enqueue_health(db, "@systemd", [], 1, now, stamp, 1))
        for row in rows:
            if type(row) is not dict or set(row) != {"unit", "state", "result", "observation_state"}:
                raise ValueError("Invalid unit row")
            unit = readonly.systemd_status.services.valid_unit(row["unit"])
            if unit in seen:
                raise ValueError("Duplicate unit observation")
            seen.add(unit)
            state, result = row["state"], row["result"]
            if row["observation_state"] == "source_unavailable" and (state, result) == ("unknown", "unknown"):
                kinds, clear = ["unit_unavailable"], 0
            elif (row["observation_state"] == "unit_state_observed"
                  and state in readonly.systemd_status.services.STATES
                  and result in readonly.systemd_status.services.diagnostics.UNIT_RESULTS):
                kinds = ["unit_failed"] if state == "failed" else []
                clear = 3 if (state, result) == ("active", "success") else 2
            else:
                raise ValueError("Invalid unit observation state")
            events.extend(enqueue_health(db, unit, kinds, clear, now, stamp, 3))
        return {**health_result(db, events),
                "coverage_complete": (report.get("coverage_complete") is True and
                                      all(row["observation_state"] == "unit_state_observed" for row in rows))}


def resource_episode(db, metric, percent, now, stamp):
    """Alert on three high samples 40-150 seconds apart; never on one spike.

    Bit 1 is persistent episode suppression; bits 2/4 are consecutive sample
    progress. Missing evidence resets progress, but never clears an alert.
    """
    target = "resource:" + metric
    high, low = RESOURCE_THRESHOLDS[metric]
    old = db.execute("SELECT * FROM health_checkpoint WHERE target=?", (target,)).fetchone()
    mask = old["active_mask"] if old is not None else 0
    if (mask not in (0, 1, 2, 3, 4, 5)
            or (old is not None and stamp < old["last_seen"])):
        raise ValueError("Invalid resource checkpoint")
    if old is not None and stamp == old["last_seen"]:
        return []
    if percent is None or percent < high:
        clear = 7 if percent is not None and percent <= low else 6
        return enqueue_health(db, target, [], clear, now, stamp, 7)
    gap = stamp - old["last_seen"] if old is not None else 0
    # Too-close manual checks cannot advance the confirmation window.
    if old is not None and mask & 6 and 0 < gap < 40:
        return []
    previous = mask & 6 if 40 <= gap <= 150 else 0
    if previous == 4:
        return enqueue_health(db, target, ["resource_" + metric], 6, now, stamp, 7)
    progress = 4 if previous == 2 else 2
    if old is None:
        if db.execute("SELECT COUNT(*) FROM health_checkpoint").fetchone()[0] >= MAX_HEALTH_TARGETS:
            raise ValueError("Health checkpoint limit")
        db.execute("INSERT INTO health_checkpoint VALUES (?,?,?)", (target, stamp, progress))
    else:
        db.execute("UPDATE health_checkpoint SET last_seen=?,active_mask=? WHERE target=?",
                   (stamp, (mask & 1) | progress, target))
    return []


def poll_resources(directory):
    report = readonly.observe_system_resources(sample_cpu=True)
    now = int(time.time())
    stamp = health_stamp(report, "local_procfs", now)
    values = dict.fromkeys(RESOURCE_THRESHOLDS)
    cpu = report.get("cpu_busy_percent")
    if native.integer(cpu, 0, 100):
        values["cpu"] = cpu
    if report["observation_state"] == "resources_observed":
        total, available, swap, free = (report[key] for key in
            ("memory_total_bytes", "memory_available_bytes", "swap_total_bytes", "swap_free_bytes"))
        if not (native.integer(total, 1, 2**63 - 1) and native.integer(available, 0, total)
                and native.integer(swap, 0, 2**63 - 1) and native.integer(free, 0, swap)):
            raise ValueError("Invalid aggregate memory evidence")
        values["ram"] = 100 * (total - available) // total
        values["swap"] = 100 * (swap - free) // swap if swap else 0
    elif report["observation_state"] != "source_unavailable":
        raise ValueError("Unknown resource observation")
    with transaction(directory, create=True, upgrade=True) as db:
        incomplete = any(value is None for value in values.values())
        events = enqueue_health(db, "@resources", ["resource_unavailable"] if incomplete else [],
                                0 if incomplete else 1, now, stamp, 1)
        for metric, value in values.items():
            events.extend(resource_episode(db, metric, value, now, stamp))
        return {**health_result(db, events), "coverage_complete": not incomplete}


def validate_docker_selection(expected, maintenance):
    docker = readonly.docker_status
    if (type(expected) is not list or not 1 <= len(expected) <= docker.MAX_CONTAINERS
            or any(not docker.valid_name(name) for name in expected)
            or len(set(expected)) != len(expected)
            or type(maintenance) is not dict
            or any(name not in expected or not native.integer(until, 1, native.MAX_EPOCH)
                   for name, until in maintenance.items())):
        raise ValueError("Invalid expected-running selection")


def docker_episode(db, target, kind, healthy, suppressed, now, stamp):
    """Require two distinct, recent captures of the same symptom.

    Lower three bits are durable alert suppression; upper three are
    candidate symptoms. Unknown or maintenance evidence never rearms an
    already alerted symptom. Re-reading one snapshot cannot confirm it.
    """
    old = db.execute("SELECT * FROM health_checkpoint WHERE target=?", (target,)).fetchone()
    mask = old["active_mask"] if old is not None else 0
    if not native.integer(mask, 0, 63) or (old is not None and stamp < old["last_seen"]):
        raise ValueError("Docker checkpoint invalid or capture regressed")
    if old is not None and stamp == old["last_seen"]:
        # A maintenance declaration may change between reads of a single
        # snapshot. Withdraw any candidate observed before maintenance.
        if suppressed:
            return enqueue_health(db, target, [], 56, now, stamp, 63)
        return []
    if healthy and not suppressed:
        return enqueue_health(db, target, [], 63, now, stamp, 63)
    if suppressed or kind is None:
        return enqueue_health(db, target, [], 56, now, stamp, 63)
    bit = HEALTH_KINDS[kind][0]
    candidate = bit << 3
    confirmed = (old is not None and mask & candidate
                 and 0 < stamp - old["last_seen"] <= readonly.docker_status.MAX_AGE)
    events = enqueue_health(db, target, [kind] if confirmed else [], 56, now, stamp, 63)
    if old is None:
        if db.execute("SELECT COUNT(*) FROM health_checkpoint").fetchone()[0] >= MAX_HEALTH_TARGETS:
            raise ValueError("Health checkpoint limit")
        db.execute("INSERT INTO health_checkpoint VALUES (?,?,?)", (target, stamp, candidate))
    else:
        db.execute("UPDATE health_checkpoint SET active_mask=active_mask|? WHERE target=?",
                   (candidate, target))
    return events


def poll_docker(directory, expected, maintenance):
    validate_docker_selection(expected, maintenance)
    docker = readonly.docker_status
    now = int(time.time())
    try:
        snapshot = docker.validate_snapshot(native.read_snapshot_data(DOCKER_INPUT, limit=docker.MAX_BYTES))
        stamp = snapshot["captured_at_epoch"]
        if not 0 <= now - stamp <= docker.MAX_AGE:
            raise ValueError("Stale or future Docker capture")
    except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        with transaction(directory, create=True, upgrade=True) as db:
            return health_result(db, enqueue_health(
                db, "@docker", ["docker_unavailable"], 0, now, now, 1))
    rows = {row["name"]: row for row in snapshot["containers"]}
    with transaction(directory, create=True, upgrade=True) as db:
        events = enqueue_health(db, "@docker", [], 1, now, now, 1)
        for name in sorted(expected):
            row = rows.get(name)
            kind = None
            healthy = False
            if row is None:
                kind = "docker_missing"
            elif row["state"] in ("exited", "dead", "restarting", "created"):
                kind = "docker_failed"
            elif row["state"] == "running":
                if row["health"] == "unhealthy":
                    kind = "docker_unhealthy"
                elif row["health"] in ("healthy", "none"):
                    healthy = True
            # Paused, removing and health starting are not established failures.
            # Historical restart counts, exit codes and OOM flags alone do
            # not establish a currently failing running container.
            events.extend(docker_episode(db, "docker:" + name, kind, healthy,
                          now < maintenance.get(name, 0), now, stamp))
        return health_result(db, events)


def health_result(db, events):
    return {"queued_event_ids": events, "pending_count": pending_count(db),
            "delivery_attempted": False, "execution_authorized": False,
            "incident_closure_authorized": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("poll-aio", "poll-root", "poll-systemd", "poll-resources", "list-pending",
                                           "history", "export-history", "retention-preview", "retention-apply"))
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--retention-digest")
    args = parser.parse_args(argv)
    if (args.command == "retention-apply") != (args.retention_digest is not None):
        parser.error("retention-apply requires --retention-digest; not valid for other commands")
    try:
        commands = {"poll-aio": poll_aio, "poll-root": poll_root,
                    "poll-systemd": poll_systemd, "poll-resources": poll_resources, "list-pending": list_pending,
                    "history": history, "export-history": export_history, "retention-preview": retention_preview,
                    "retention-apply": lambda directory: retention_apply(directory, args.retention_digest)}
        result = commands[args.command](args.state_dir)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, OverflowError, RecursionError):
        print("ERROR: notification ledger or observation refused; no delivery attempted", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
