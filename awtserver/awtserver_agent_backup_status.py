"""Advisory daily SnapRAID AIO completion-window observation.

No backup execution, cron discovery, native verification, or private ledger.
The operator declares the existing schedule and log timezone explicitly.
"""
from __future__ import annotations

from datetime import datetime, time as wall_time, timedelta
from pathlib import Path
import re
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import awtserver_agent_native_status as native
import awtserver_agent_incidents as incidents

SELECTION = Path("/etc/awtserver-agent/aio-schedule-observation.json")
ZONE = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")
REFUSALS = (OSError, ValueError, TypeError, KeyError, OverflowError,
            RecursionError, ZoneInfoNotFoundError)


def validate_selection(value):
    if (type(value) is not dict
            or set(value) != {"schema_version", "timezone", "daily_time", "grace_seconds"}
            or not native.integer(value["schema_version"], 1, 1)
            or type(value["timezone"]) is not str or len(value["timezone"]) > 128
            or not ZONE.fullmatch(value["timezone"])
            or type(value["daily_time"]) is not str
            or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value["daily_time"])
            or not native.integer(value["grace_seconds"], 60, 20 * 3600)):
        raise ValueError("Invalid daily observation schedule")
    ZoneInfo(value["timezone"])
    return dict(value)


def read_selection():
    return validate_selection(native.read_snapshot_data(SELECTION))


def unambiguous_epoch(local, zone):
    # AIO wall-clock timestamps have no UTC offset. Reject both a nonexistent
    # local time and a repeated time, rather than guessing either DST fold.
    epochs = set()
    for fold in (0, 1):
        candidate = local.replace(tzinfo=zone, fold=fold)
        epoch = int(candidate.timestamp())
        if datetime.fromtimestamp(epoch, zone).replace(tzinfo=None) == local:
            epochs.add(epoch)
    if len(epochs) != 1:
        raise ValueError("Ambiguous or nonexistent local time")
    return epochs.pop()


def latest_window(selection, now):
    zone = ZoneInfo(selection["timezone"])
    clock = wall_time.fromisoformat(selection["daily_time"])
    local = datetime.fromtimestamp(now, zone).replace(tzinfo=None)
    scheduled = datetime.combine(local.date(), clock)
    # Wall time comparison selects the date only; conversion verifies fold.
    if local < scheduled:
        scheduled -= timedelta(days=1)
    due = unambiguous_epoch(scheduled, zone)
    if due > now:
        raise ValueError("Uncertain schedule window")
    return due, due + selection["grace_seconds"], zone


def evaluate(selection, observation, now):
    selection = validate_selection(selection)
    due, deadline, zone = latest_window(selection, now)
    result = {"due_epoch": due, "deadline_epoch": deadline,
              "declared_timezone": selection["timezone"],
              "deadline_reached": now >= deadline,
              "schedule_verified_against_scheduler": False,
              "job_activity_verified": False,
              "native_success_verified": False}
    if observation["observation_state"] == "source_unavailable":
        return {**result, "observation_state": "source_unavailable",
                "window_state": "log_unavailable"}
    stamps = {}
    for field in ("latest_recognized_event", "last_reported_completion",
                  "last_reported_failure", "last_terminal_event",
                  "last_unclassified_warning"):
        event = observation[field]
        if event is None:
            stamps[field] = None
            continue
        stamp = unambiguous_epoch(datetime.strptime(event["local_time"], "%Y-%m-%d %H:%M:%S"), zone)
        if stamp > now:
            raise ValueError("Future log event")
        stamps[field] = stamp
    latest = stamps["latest_recognized_event"]
    if any(stamp is not None and (latest is None or stamp > latest)
           for stamp in stamps.values()):
        raise ValueError("Inconsistent log event ordering")
    completion = stamps["last_reported_completion"]
    failure = stamps["last_reported_failure"]
    terminal = observation["last_terminal_event"]
    warning = stamps["last_unclassified_warning"]
    result.update(last_reported_completion_epoch=completion,
                  last_reported_failure_epoch=failure,
                  tail_limited=observation["tail_limited"],
                  partial_final_line=observation["partial_final_line"],
                  invalid_event_timestamp=observation["invalid_event_timestamp"])
    failed_in_window = (terminal is not None
                        and terminal["event"] in incidents.AIO_FAILURES
                        and stamps["last_terminal_event"] >= due)
    warning_in_window = (warning is not None and warning >= due
                         and (completion is None or warning >= completion))
    if failed_in_window or warning_in_window:
        state, window = "review_required", "failure_or_warning_reported_in_window"
    elif observation["partial_final_line"] or observation["invalid_event_timestamp"]:
        state, window = "inconclusive", "incomplete_log_evidence"
    elif completion is not None and completion >= due:
        state, window = "completion_reported_only", "completion_reported_in_window"
    elif now >= deadline:
        state, window = "review_required", "overdue_no_reported_completion"
    else:
        state, window = "inconclusive", "awaiting_reported_completion"
    return {**result, "observation_state": state, "window_state": window}


def observe_schedule(observe_aio):
    """The caller supplies the existing trusted no-argument AIO observer."""
    now = int(time.time())
    report = {"source": "declared_daily_aio_schedule", "observed_at_epoch": now,
              "observation_state": "source_unavailable",
              "window_state": "schedule_or_evidence_unavailable",
              "native_success_verified": False, "live_state_verified": False,
              "job_activity_verified": False, "schedule_verified_against_scheduler": False,
              "execution_authorized": False, "incident_closure_authorized": False}
    try:
        selection = read_selection()
        observation = observe_aio()
        finished = int(time.time())
        if finished < now or finished - now > 15 or read_selection() != selection:
            return report
        report.update(evaluate(selection, observation, finished), observed_at_epoch=finished)
    except REFUSALS:
        pass
    return report

