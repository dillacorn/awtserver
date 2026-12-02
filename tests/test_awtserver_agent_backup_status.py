"""Daily advisory AIO schedule checks, using reviewed synthetic log events."""
from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_backup_status as status
import awtserver_agent_readonly as readonly

POLICY = dict(schema_version=1, timezone="UTC", daily_time="01:30", grace_seconds=3600)
COMPLETE = "INFO: '[COMPLETED] DIFF + SYNC + SCRUB Jobs (SnapRAID on fixture)'"
FAIL = "WARN: 'The array is NOT fully synced. Stopping the script.'"
WARNING = "WARN: 'unrecognized fixture warning'"
START = "INFO: 'SnapRAID SYNC Job started'"


def epoch(stamp):
    return int(datetime.fromisoformat(stamp).replace(tzinfo=timezone.utc).timestamp())


def observation(*events, partial=False):
    text = "".join(f"[{stamp}] snapraid-aio-script.sh: {msg}\n" for stamp, msg in events)
    if partial:
        text += "partial"
    value = readonly.incidents.inspect_aio_log(text.encode())
    return {**value, "observation_state": readonly.incidents.aio_observation_state(value),
            "tail_limited": False}


class BackupStatusTests(unittest.TestCase):
    def test_schedule_validation(self):
        self.assertEqual(status.validate_selection(POLICY), POLICY)
        for changes in (dict(schema_version=True), dict(timezone="../UTC"),
                        dict(timezone="Not/AZone"), dict(daily_time="24:00"),
                        dict(grace_seconds=0), dict(grace_seconds=86400),
                        dict(command="sync")):
            with self.subTest(changes=changes), self.assertRaises(status.REFUSALS):
                status.validate_selection(POLICY | changes)

    def test_before_due_uses_previous_window(self):
        due, deadline, _ = status.latest_window(POLICY, epoch("2026-01-02 00:00:00"))
        self.assertEqual(due, epoch("2026-01-01 01:30:00"))
        self.assertEqual(deadline, epoch("2026-01-01 02:30:00"))

    def test_awaiting_and_overdue_boundary(self):
        old = observation(("2026-01-01 02:00:00", COMPLETE))
        for stamp, expected in (("2026-01-02 02:29:59", "awaiting_reported_completion"),
                                ("2026-01-02 02:30:00", "overdue_no_reported_completion")):
            result = status.evaluate(POLICY, old, epoch(stamp))
            self.assertEqual(result["window_state"], expected)
            self.assertFalse(result["native_success_verified"])
            self.assertFalse(result["job_activity_verified"])

    def test_completion_is_not_verified_success(self):
        value = observation(("2026-01-02 02:00:00", COMPLETE))
        result = status.evaluate(POLICY, value, epoch("2026-01-02 03:00:00"))
        self.assertEqual(result["window_state"], "completion_reported_in_window")
        self.assertEqual(result["observation_state"], "completion_reported_only")
        self.assertFalse(result["native_success_verified"])
        self.assertFalse(result["schedule_verified_against_scheduler"])

    def test_failure_after_completion_and_running_not_verified(self):
        for msg in (FAIL, WARNING):
            value = observation(("2026-01-02 01:50:00", COMPLETE),
                                ("2026-01-02 02:10:00", msg),
                                ("2026-01-02 02:20:00", START))
            result = status.evaluate(POLICY, value, epoch("2026-01-02 03:00:00"))
            self.assertEqual(result["window_state"], "failure_or_warning_reported_in_window")
        result = status.evaluate(POLICY, observation(("2026-01-02 01:50:00", START)),
                                 epoch("2026-01-02 03:00:00"))
        self.assertEqual(result["window_state"], "overdue_no_reported_completion")
        self.assertFalse(result["job_activity_verified"])

    def test_partial_log_and_missing_source(self):
        result = status.evaluate(POLICY, observation(partial=True), epoch("2026-01-02 03:00:00"))
        self.assertEqual(result["window_state"], "incomplete_log_evidence")
        self.assertTrue(result["deadline_reached"])
        result = status.evaluate(POLICY, {"observation_state": "source_unavailable"},
                                 epoch("2026-01-02 03:00:00"))
        self.assertEqual(result["window_state"], "log_unavailable")
        self.assertEqual(result["observation_state"], "source_unavailable")

    def test_dst_gap_and_fold_are_not_guessed(self):
        zone = ZoneInfo("America/New_York")
        for stamp in ("2026-03-08 02:30:00", "2026-11-01 01:30:00"):
            with self.assertRaises(ValueError):
                status.unambiguous_epoch(datetime.fromisoformat(stamp), zone)
        self.assertEqual(status.unambiguous_epoch(datetime(2026, 1, 2, 1, 30), zone),
                         epoch("2026-01-02 06:30:00"))

    def test_future_and_out_of_order_event_refused(self):
        for events in ((("2026-01-02 04:00:00", COMPLETE),),
                       (("2026-01-02 02:30:00", COMPLETE), ("2026-01-02 02:00:00", START))):
            with self.assertRaises(ValueError):
                status.evaluate(POLICY, observation(*events), epoch("2026-01-02 03:00:00"))

    def test_dispatch_no_config_or_remote_arguments(self):
        with patch.object(readonly.os, "geteuid", return_value=65534), \
                patch.object(status, "read_selection", side_effect=OSError("private")), \
                patch.object(readonly, "observe_snapraid") as source:
            self.assertIn("observe_aio_schedule", readonly.dispatch("get_capabilities", {})["tools"])
            report = readonly.dispatch("observe_aio_schedule", {})
            self.assertEqual(report["observation_state"], "source_unavailable")
            self.assertNotIn("private", str(report))
            source.assert_not_called()
            with self.assertRaises(ValueError):
                readonly.dispatch("observe_aio_schedule", {"timezone": "UTC"})

    def test_selection_change_discards_observation(self):
        with patch.object(status, "read_selection", side_effect=[POLICY, POLICY | {"daily_time": "02:00"}]), \
                patch.object(status.time, "time", return_value=epoch("2026-01-02 03:00:00")):
            report = status.observe_schedule(lambda: observation(("2026-01-02 02:00:00", COMPLETE)))
        self.assertEqual(report["observation_state"], "source_unavailable")
        self.assertNotIn("due_epoch", report)
        self.assertFalse(report["execution_authorized"])


if __name__ == "__main__":
    unittest.main()

