"""Notification projection from the separate approved Docker snapshot."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_notifications as queue


@unittest.skipIf(os.geteuid() == 0, "Private outbox requires ordinary user")
class DockerNotifications(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.now = 10000

    def row(self, name="app", state="running", health="none", restarts=0):
        return dict(name=name, state=state, health=health, restart_count=restarts,
                    exit_code=0, oom_killed=False, compose_project=None, compose_service=None)

    def poll(self, rows, *, stamp=None, maintenance=None, expected=None):
        with patch.object(queue.time, "time", return_value=self.now), \
                patch.object(queue.native, "read_snapshot_data", return_value=dict(
                    schema_version=1, captured_at_epoch=self.now if stamp is None else stamp,
                    containers=rows)):
            result = queue.poll_docker(self.directory, expected or ["app"], maintenance or {})
        self.now += 120
        return result

    def kinds(self):
        return [e["kind"] for e in queue.list_pending(self.directory)["events"]]

    def test_distinct_captures_dedup_and_rearm(self):
        bad = self.row(health="unhealthy")
        stamp = self.now
        self.assertEqual(self.poll([bad])["queued_event_ids"], [])
        self.assertEqual(self.poll([bad], stamp=stamp)["queued_event_ids"], [])
        self.assertEqual(len(self.poll([bad])["queued_event_ids"]), 1)
        self.poll([bad])
        self.poll([self.row(health="starting")])
        self.poll([bad])
        self.poll([bad])
        self.assertEqual(self.kinds(), ["docker_unhealthy"])
        self.poll([self.row(health="healthy")])
        self.poll([bad])
        self.poll([bad])
        self.assertEqual(self.kinds(), ["docker_unhealthy", "docker_unhealthy"])

    def test_intentional_unused_historical_restarts_and_maintenance(self):
        rows = [self.row("qbittorrent-init", "exited"), self.row(restarts=8)]
        self.poll(rows)
        self.poll(rows)
        self.assertEqual(self.kinds(), [])
        rows = [self.row(state="exited")]
        until = self.now + 500
        self.poll(rows, maintenance={"app": until})
        self.poll(rows, maintenance={"app": until})
        self.assertEqual(self.kinds(), [])
        self.now = until + 1
        self.poll(rows)
        self.poll(rows)
        self.assertEqual(self.kinds(), ["docker_failed"])

    def test_expected_running_created_detects_failed_launch(self):
        rows = [self.row(state="created"), self.row("qbittorrent-init", "created")]
        self.assertEqual(self.poll(rows)["queued_event_ids"], [])
        self.assertEqual(len(self.poll(rows)["queued_event_ids"]), 1)
        self.assertEqual(self.kinds(), ["docker_failed"])
        self.assertEqual(queue.list_pending(self.directory)["events"][0]["target"], "docker:app")

    def test_maintenance_on_same_capture_withdraws_candidate(self):
        bad = self.row(state="exited")
        stamp = self.now
        self.poll([bad])
        until = self.now + 10
        self.poll([bad], stamp=stamp, maintenance={"app": until})
        self.poll([bad])
        self.assertEqual(self.kinds(), [])
        self.poll([bad])
        self.assertEqual(self.kinds(), ["docker_failed"])

    def test_missing_and_stale_not_mass_failure(self):
        self.poll([], stamp=self.now-301)
        self.poll([], stamp=self.now-301)
        self.poll([])
        self.poll([])
        self.assertEqual(self.kinds(), ["docker_unavailable", "docker_missing"])

    def test_enrolled_fleet_above_original_checkpoint_limit(self):
        names = ["app" + str(i) for i in range(129)]
        rows = [self.row(name, health="unhealthy") for name in names]
        self.assertEqual(self.poll(rows, expected=names)["queued_event_ids"], [])
        self.assertEqual(len(self.poll(rows, expected=names)["queued_event_ids"]), len(names))
        self.assertEqual(queue.history(self.directory)["health_checkpoint_count"], len(names))

    def test_unreviewed_fields_not_persisted(self):
        row = self.row()
        row["secret"] = "PRIVATE_SENTINEL"
        self.poll([row])
        events = queue.list_pending(self.directory)["events"]
        self.assertEqual([e["kind"] for e in events], ["docker_unavailable"])
        self.assertNotIn("PRIVATE_SENTINEL", repr(events))
        with self.assertRaises(ValueError):
            queue.poll_docker(self.directory, ["private/path"], {})

if __name__ == "__main__":
    unittest.main()
