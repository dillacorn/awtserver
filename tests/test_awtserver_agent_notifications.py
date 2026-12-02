"""Durable notification deduplication, no delivery or actual backup execution."""
from contextlib import closing
import fcntl
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_notifications as queue

STATES = {
    "failure_or_warning_reported_in_window": "review_required",
    "overdue_no_reported_completion": "review_required",
    "completion_reported_in_window": "completion_reported_only",
    "awaiting_reported_completion": "inconclusive",
    "incomplete_log_evidence": "inconclusive",
    "schedule_or_evidence_unavailable": "source_unavailable",
}


@unittest.skipIf(os.geteuid() == 0, "Private outbox requires ordinary user")
class NotificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.path = self.directory / queue.DB_NAME
        self.now = 10000
        clock = patch.object(queue.time, "time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def report(self, state):
        value = dict(source="declared_daily_aio_schedule", observed_at_epoch=self.now,
                     window_state=state, observation_state=STATES[state],
                     native_success_verified=False, execution_authorized=False,
                     incident_closure_authorized=False)
        if state != "schedule_or_evidence_unavailable":
            due = self.now - 600
            deadline = self.now + 600 if state == "awaiting_reported_completion" else due + 300
            value.update(due_epoch=due, deadline_epoch=deadline)
        return value

    def poll(self, state, **changes):
        with patch.object(queue.readonly.backup_status, "observe_schedule",
                          return_value={**self.report(state), **changes}):
            result = queue.poll_aio(self.directory)
        self.assertFalse(result["delivery_attempted"])
        self.assertFalse(result["execution_authorized"])
        self.assertFalse(result["incident_closure_authorized"])
        self.now += 1
        return result

    def pending(self):
        return queue.list_pending(self.directory)

    def test_quiet_completion_and_durable_deduplication(self):
        self.assertEqual(self.poll("completion_reported_in_window")["pending_count"], 0)
        first = self.poll("overdue_no_reported_completion")
        self.assertIsNotNone(first["queued_event_id"])
        self.now += 86400
        again = self.poll("overdue_no_reported_completion")
        self.assertIsNone(again["queued_event_id"])
        self.assertEqual(again["pending_count"], 1)
        event = self.pending()["events"][0]
        self.assertEqual(event["event_id"], first["queued_event_id"])
        self.assertEqual(event["delivery_state"], "pending")
        self.assertFalse(event["native_success_verified"])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_distinct_symptoms_and_recurrence(self):
        self.poll("overdue_no_reported_completion")
        self.poll("failure_or_warning_reported_in_window")
        self.assertIsNone(self.poll("awaiting_reported_completion")["queued_event_id"])
        self.assertIsNone(self.poll("overdue_no_reported_completion")["queued_event_id"])
        self.assertIsNone(self.poll("failure_or_warning_reported_in_window")["queued_event_id"])
        self.poll("completion_reported_in_window")
        self.assertEqual(self.poll("overdue_no_reported_completion")["pending_count"], 3)
        self.assertEqual(len(self.pending()["events"]), 3)

    def test_unknown_does_not_reset_backup_symptom(self):
        self.poll("overdue_no_reported_completion")
        self.assertEqual(self.poll("schedule_or_evidence_unavailable")["pending_count"], 2)
        self.assertIsNone(self.poll("incomplete_log_evidence")["queued_event_id"])
        self.assertIsNone(self.poll("overdue_no_reported_completion")["queued_event_id"])
        self.assertEqual(self.poll("schedule_or_evidence_unavailable")["pending_count"], 3)

    def test_no_raw_text_or_model_message(self):
        self.poll("failure_or_warning_reported_in_window", raw_secret="private sentinel",
                  message="run arbitrary command")
        self.assertNotIn("private sentinel", str(self.pending()))
        self.assertNotIn("run arbitrary command", str(self.pending()))

    def test_refuse_stale_authority_and_invalid_window(self):
        for changes in ({"observed_at_epoch": self.now-31}, {"execution_authorized": True},
                        {"native_success_verified": True}, {"deadline_epoch": self.now+1},
                        {"observation_state": "status_reported_only"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.poll("overdue_no_reported_completion", **changes)
        self.assertEqual(self.poll("overdue_no_reported_completion")["pending_count"], 1)

    def test_full_outbox_preserves_and_retries_without_losing_event(self):
        self.poll("overdue_no_reported_completion")
        with patch.object(queue, "MAX_EVENTS", 1), self.assertRaises(ValueError):
            self.poll("failure_or_warning_reported_in_window")
        self.assertEqual(self.pending()["pending_count"], 1)
        self.assertEqual(self.poll("failure_or_warning_reported_in_window")["pending_count"], 2)

    def test_transaction_failure_preserves_checkpoint(self):
        self.poll("overdue_no_reported_completion")
        with patch.object(queue.uuid, "uuid4", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.poll("failure_or_warning_reported_in_window")
        self.assertEqual(self.pending()["pending_count"], 1)
        self.assertEqual(self.poll("failure_or_warning_reported_in_window")["pending_count"], 2)

    def test_clock_regression_and_lock(self):
        self.poll("overdue_no_reported_completion")
        self.now -= 10
        with self.assertRaises(ValueError):
            self.poll("completion_reported_in_window")
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                self.pending()
        finally:
            os.close(fd)
        self.assertEqual(self.pending()["pending_count"], 1)

    def test_foreign_database_and_symlink(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE foreign_data(value)")
            db.commit()
        self.path.chmod(0o600)
        with self.assertRaises(ValueError):
            self.poll("overdue_no_reported_completion")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT * FROM foreign_data").fetchall(), [])
        self.path.unlink()
        foreign = self.directory / "foreign"
        foreign.write_bytes(b"preserve")
        self.path.symlink_to(foreign)
        with self.assertRaises(ValueError):
            self.poll("overdue_no_reported_completion")
        self.assertEqual(foreign.read_bytes(), b"preserve")

    def test_listing_missing_does_not_create_database(self):
        with self.assertRaises(OSError):
            self.pending()
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()

