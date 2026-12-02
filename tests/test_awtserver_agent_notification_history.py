"""Bounded local historical projection and explicit reviewed retention."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_notifications as queue


@unittest.skipIf(os.geteuid() == 0, "Private outbox requires ordinary user")
class HistoryRetention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.now = 4000000
        self.old = self.now - queue.RETENTION_AGE - 100
        clock = patch.object(queue.time, "time", return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)

    def event(self, index, state=None, active=False, recent=False):
        target = "docker:app" + str(index)
        stamp = self.now - 30 if recent else self.old
        with queue.transaction(self.directory, create=True) as db:
            identity = queue.enqueue_health(db, target, ["docker_failed"], 0, stamp, stamp, 63)[0]
            if not active:
                queue.enqueue_health(db, target, [], 63, stamp+1, stamp+1, 63)
            if state:
                db.execute("INSERT INTO delivery VALUES (?,?,?,?)",
                           (identity, stamp+2, state, None if state == "submitting" else stamp+3))
        return identity

    def test_retention_only_old_inactive_submitted_preserves_latest_and_other_states(self):
        eligible = self.event(0, "submitted")
        others = [self.event(1, "submitted", active=True), self.event(2, "uncertain"),
                  self.event(3, "submitting"), self.event(4), self.event(5, "submitted", recent=True)]
        before = queue.history(self.directory)
        self.assertEqual(before["retained_event_count"], 6)
        self.assertFalse(before["incident_closure_authorized"])
        self.assertEqual(before["pending_count"], 1)
        plan = queue.retention_preview(self.directory)
        self.assertEqual([x["event_id"] for x in plan["candidates"]], [eligible])
        self.assertEqual(queue.history(self.directory), before)
        result = queue.retention_apply(self.directory, plan["plan_sha256"])
        self.assertEqual(result["removed_count"], 1)
        after = queue.history(self.directory)
        self.assertEqual({x["event_id"] for x in after["events"]}, set(others))
        self.assertEqual(after["health_checkpoint_count"], 6)
        self.assertEqual(after["submission_counts"], {"submitted": 2, "submitting": 1, "uncertain": 1})
        with self.assertRaises(ValueError):
            queue.retention_apply(self.directory, plan["plan_sha256"])

    def test_latest_old_attempt_preserved_even_when_eligible(self):
        self.event(0, "submitted")
        self.assertEqual(queue.retention_preview(self.directory)["candidates"], [])

    def test_changed_suppression_refuses_preview_and_preserves_everything(self):
        self.event(0, "submitted")
        self.event(1, "submitted", recent=True)
        plan = queue.retention_preview(self.directory)
        with queue.transaction(self.directory, create=False) as db:
            db.execute("UPDATE health_checkpoint SET active_mask=1 WHERE target='docker:app0'")
        with self.assertRaises(ValueError):
            queue.retention_apply(self.directory, plan["plan_sha256"])
        self.assertEqual(queue.history(self.directory)["retained_event_count"], 2)

    def test_invalid_delivery_refuses_history_and_retention(self):
        self.event(0, "submitted")
        with queue.transaction(self.directory, create=False) as db:
            db.execute("UPDATE delivery SET finished_at=0")
        for operation in (queue.history, queue.retention_preview):
            with self.assertRaises(ValueError):
                operation(self.directory)

    def test_bounded_history_and_plan(self):
        for index in range(queue.LIST_LIMIT + 2):
            self.event(index, "submitted")
        self.event(queue.LIST_LIMIT + 2, "submitted", recent=True)
        report = queue.history(self.directory)
        self.assertTrue(report["more_history"])
        self.assertEqual(len(report["events"]), queue.LIST_LIMIT)
        self.assertEqual(len(queue.retention_preview(self.directory)["candidates"]), queue.LIST_LIMIT)

    def test_missing_ledger_does_not_create(self):
        for operation in (queue.history, queue.retention_preview):
            with self.assertRaises(OSError):
                operation(self.directory)
        self.assertFalse((self.directory / queue.DB_NAME).exists())


if __name__ == "__main__":
    unittest.main()
