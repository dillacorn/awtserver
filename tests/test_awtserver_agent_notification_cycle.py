"""Integration of the actual scheduled cycle, durable queue and ntfy projection.

Synthetic observations and HTTP responses only: never contact a server,
read a host policy, or bypass a production guard outside this test.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_notification_ntfy as sender

queue = sender.queue
ntfy = sender.ntfy


@unittest.skipIf(os.geteuid() == 0, "Private outbox requires ordinary user")
class ScheduledCycleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.now = 10000
        self.stamp = self.now
        self.health = "healthy"
        self.http_status = 200
        self.policy = ("notify.example.ts.net", "synthetic", None)
        self.sources = {
            "schema_version": 1, "root": False, "aio": False,
            "systemd": False, "docker": {
                "expected_running": ["synthetic-app"],
                "maintenance_until_epoch": {},
            },
        }
        for target, name, kwargs in (
            (sender, "STATE", dict(new=self.directory)),
            (sender, "guard", {}),
            (sender, "read_sources", dict(side_effect=lambda: sender.validate_sources(self.sources))),
            (queue.time, "time", dict(side_effect=lambda: self.now)),
            (queue.native, "read_snapshot_data", dict(side_effect=self.snapshot)),
            (ntfy, "read_policy", dict(side_effect=lambda: self.policy)),
            (ntfy.http.client, "HTTPSConnection", {}),
        ):
            ctx = patch.object(target, name, **kwargs)
            value = ctx.start()
            self.addCleanup(ctx.stop)
            if name == "HTTPSConnection":
                self.http = value
        self.conn = self.http.return_value
        self.conn.getresponse.side_effect = self.response

    def snapshot(self, path, **kwargs):
        self.assertEqual(path, queue.DOCKER_INPUT)
        return {
            "schema_version": 1, "captured_at_epoch": self.stamp,
            "containers": [
                dict(name="synthetic-app", state="running", health=self.health,
                     restart_count=8, exit_code=0, oom_killed=False,
                     compose_project=None, compose_service=None),
                dict(name="synthetic-init", state="exited", health="none",
                     restart_count=0, exit_code=0, oom_killed=False,
                     compose_project=None, compose_service=None),
            ],
        }

    def response(self):
        call = self.conn.request.call_args
        self.assertEqual(call.args, ("POST", "/synthetic"))
        self.assertNotIn("Authorization", call.kwargs["headers"])
        raw = call.kwargs["body"].decode()
        response = self.conn.getresponse.return_value
        response.status = self.http_status
        response.read.return_value = json.dumps({
            "event": "message", "topic": "synthetic", "message": raw,
            "id": "synthetic-receipt",
        }).encode()
        return response

    def cycle(self, *, advance=60, capture=False):
        self.now += advance
        if capture:
            self.stamp = self.now
        report = sender.run("cycle", True)
        self.assertFalse(report["execution_authorized"])
        self.assertFalse(report["incident_closure_authorized"])
        return report

    def confirm_failure(self):
        self.health = "unhealthy"
        self.assertEqual(self.cycle(capture=True)["submission_state"], "no_pending_event")
        self.assertEqual(self.cycle()["submission_state"], "no_pending_event")
        self.conn.request.assert_not_called()
        return self.cycle(capture=True)

    def test_healthy_dedup_recurrence_and_payload(self):
        self.assertEqual(self.cycle()["submission_state"], "no_pending_event")
        report = self.confirm_failure()
        self.assertEqual(report["submission_state"], "submitted")
        self.assertFalse(report["delivery_verified"])
        event_id = report["event_id"]
        raw = self.conn.request.call_args.kwargs["body"].decode()
        self.assertEqual(raw, "synthetic-app: Running container repeatedly reported unhealthy.")
        self.assertEqual(self.conn.request.call_args.kwargs["headers"]["Title"],
                         "Awtserver: Container unhealthy")
        self.assertNotIn("No automatic repair attempted.", raw)
        self.assertNotIn(event_id, raw)
        self.assertNotIn("synthetic-init", raw)
        self.assertEqual(self.cycle(capture=True)["submission_state"], "no_pending_event")
        self.health = "healthy"
        self.cycle(capture=True)
        self.health = "unhealthy"
        self.cycle(capture=True)
        second = self.cycle(capture=True)
        self.assertEqual(second["submission_state"], "submitted")
        self.assertNotEqual(event_id, second["event_id"])
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertEqual(queue.list_pending(self.directory)["submission_counts"], {"submitted": 2})

    def test_uncertain_response_not_replayed(self):
        self.http_status = 500
        self.assertEqual(self.confirm_failure()["submission_state"], "uncertain")
        self.http_status = 200
        self.assertEqual(self.cycle(capture=True)["submission_state"], "no_pending_event")
        self.conn.request.assert_called_once()
        self.assertEqual(queue.list_pending(self.directory)["submission_counts"], {"uncertain": 1})

    def test_poll_failure_does_not_block_existing_pending(self):
        # Poll twice without delivery; a later failed source-policy read
        # must not lose the already committed event.
        self.health = "unhealthy"
        self.stamp = self.now
        sender.run("poll", True)
        self.now += 120
        self.stamp = self.now
        sender.run("poll", True)
        with patch.object(sender, "read_sources", side_effect=ValueError("PRIVATE_SENTINEL")):
            report = self.cycle()
        self.assertTrue(report["poll_failed"])
        self.assertEqual(report["submission_state"], "submitted")
        self.assertNotIn("PRIVATE_SENTINEL", repr(report))
        self.conn.request.assert_called_once()

    def test_interrupted_claim_blocks_replay_but_not_poll(self):
        self.health = "unhealthy"
        sender.run("poll", True)
        self.now += 120
        self.stamp = self.now
        sender.run("poll", True)
        state, event = ntfy.delivery.claim(self.directory)
        self.assertEqual(state, "claimed")
        self.assertIsNotNone(event)
        report = self.cycle(capture=True)
        self.assertEqual(report["submission_state"], "submission_needs_review")
        self.assertFalse(report["poll_failed"])
        self.conn.request.assert_not_called()
        self.assertEqual(queue.list_pending(self.directory)["submission_counts"], {"submitting": 1})

    def test_interrupted_claim_does_not_silence_distinct_future_incident(self):
        self.health = "unhealthy"
        sender.run("poll", True)
        self.now += 120
        self.stamp = self.now
        sender.run("poll", True)
        state, first = ntfy.delivery.claim(self.directory)
        self.assertEqual(state, "claimed")
        self.health = "healthy"
        self.cycle(capture=True)
        self.health = "unhealthy"
        self.cycle(capture=True)
        report = self.cycle(capture=True)
        self.assertEqual(report["submission_state"], "submitted")
        self.assertTrue(report["prior_submissions_need_review"])
        self.assertNotEqual(report["event_id"], first["event_id"])
        self.conn.request.assert_called_once()
        self.assertEqual(queue.list_pending(self.directory)["submission_counts"],
                         {"submitting": 1, "submitted": 1})
        self.assertEqual(self.cycle(capture=True)["submission_state"], "submission_needs_review")
        self.conn.request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
