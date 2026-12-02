"""Independent OMV entry point and nonincident notification smoke test."""
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_notification_ntfy as sender


class SenderTests(unittest.TestCase):
    def test_refusals_before_transport(self):
        for uid, confirmed, host in ((0, True, "openmediavault"),
                                     (1234, False, "openmediavault"),
                                     (1234, True, "wrong-host")):
            with patch.object(sender.os, "geteuid", return_value=uid), \
                    patch.object(sender, "omv_present", return_value=host=="openmediavault"), \
                    patch.object(sender.ntfy, "read_policy") as read:
                with self.assertRaises(ValueError):
                    sender.run("test", confirmed)
                read.assert_not_called()

    def test_fixed_test_does_not_create_or_claim_event(self):
        policy = ("notify.example.ts.net", "awtserver", None)
        with patch.object(sender, "guard") as guard, \
                patch.object(sender.ntfy, "read_policy", return_value=policy), \
                patch.object(sender.ntfy, "publish_message") as publish, \
                patch.object(sender.ntfy, "submit_enrolled") as submit:
            result = sender.run("test", True)
            guard.assert_called_once_with(True)
            publish.assert_called_once_with(policy, sender.TEST_MESSAGE,
                                            "Awtserver: test notification")
            submit.assert_not_called()
            self.assertEqual(result["submission_state"], "test_submitted")
            self.assertFalse(result["delivery_verified"])
            self.assertFalse(result["execution_authorized"])

    def test_changed_enrollment_no_send(self):
        with patch.object(sender, "guard"), \
                patch.object(sender.ntfy, "read_policy",
                             side_effect=[("a", "b", None), ("a", "c", None)]), \
                patch.object(sender.ntfy, "publish_message") as publish:
            with self.assertRaises(ValueError):
                sender.run("test", True)
            publish.assert_not_called()

    def test_cycle_continues_delivery_after_poll_failure(self):
        with patch.object(sender, "guard"), \
                patch.object(sender, "poll", side_effect=ValueError("private")), \
                patch.object(sender.ntfy, "submit_enrolled",
                             return_value={"submission_state": "no_pending_event"}) as submit:
            report = sender.run("cycle", True)
            self.assertTrue(report["poll_failed"])
            self.assertFalse(report["execution_authorized"])
            submit.assert_called_once_with(sender.STATE, allow_distinct_after_interruption=True)

    def test_source_policy_is_explicit_and_bounded(self):
        base = dict(schema_version=1, root=True, aio=False, systemd=False, docker=None)
        self.assertEqual(sender.validate_sources(base), base)
        for change in (dict(root=False), dict(root=1), dict(schema_version=True),
                       dict(docker=False), dict(docker={}),
                       dict(docker=dict(expected_running=["private/path"], maintenance_until_epoch={})),
                       dict(docker=dict(expected_running=["app"], maintenance_until_epoch={"other": 123})),
                       dict(token="PRIVATE_SENTINEL")):
            with self.assertRaises(ValueError):
                sender.validate_sources(base | change)

    def test_poll_enrollment_and_independent_failure(self):
        sources = dict(root=True, aio=False, systemd=False,
                       docker=dict(expected_running=["app"], maintenance_until_epoch={}))
        with patch.object(sender, "read_sources", return_value=sources), \
                patch.object(sender.queue, "poll_root", side_effect=ValueError), \
                patch.object(sender.queue, "poll_aio") as aio, \
                patch.object(sender.queue, "poll_systemd") as systemd, \
                patch.object(sender.queue, "poll_docker", return_value={}) as docker:
            result = sender.poll()
            self.assertTrue(result["poll_failed"])
            docker.assert_called_once_with(sender.STATE, ["app"], {})
            aio.assert_not_called()
            systemd.assert_not_called()

    def test_fixed_outbox(self):
        with patch.object(sender, "guard") as guard, \
                patch.object(sender.ntfy, "submit_enrolled") as submit:
            sender.run("deliver", True)
            guard.assert_called_once_with(True)
            submit.assert_called_once_with(sender.STATE)


if __name__ == "__main__":
    unittest.main()
