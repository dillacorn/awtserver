"""Persistent submission state, VM-only guard and simulated local MTA."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_notification_mail_vm as mail
import awtserver_agent_notifications as queue


@unittest.skipIf(os.geteuid() == 0, "Private outbox requires ordinary user")
class MailTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name).resolve()
        self.now = 10000
        for target, name, kw in (
                (mail.time, "time", dict(side_effect=lambda: self.now)),
                (mail, "guard", dict()),
                (mail, "read_policy", dict(return_value="operator@example.invalid")),
                (mail, "mail_binary", dict(return_value=(Path("/usr/sbin/sendmail"), (1, 2)))),
                (mail.subprocess, "run", dict(return_value=subprocess.CompletedProcess([], 0)))):
            mock = patch.object(target, name, **kw)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def enqueue(self, identifier="a"*32):
        with queue.transaction(self.directory, create=True) as db:
            db.execute("INSERT INTO outbox VALUES (?,?,?,?,?)",
                       (identifier, self.now, "overdue_completion", self.now-600, self.now-300))

    def submit(self):
        return mail.submit_one(self.directory, True)

    def test_success_is_submission_not_delivery_and_not_replayed(self):
        self.enqueue()
        result = self.submit()
        self.assertEqual(result["submission_state"], "submitted")
        self.assertFalse(result["delivery_verified"])
        self.assertFalse(result["execution_authorized"])
        self.run.assert_called_once()
        args, kwargs = self.run.call_args
        self.assertEqual(args[0], ["/usr/sbin/sendmail", "-t", "-oi"])
        self.assertIn(b"To: operator@example.invalid\n", kwargs["input"])
        self.assertIn(b"Message-ID: <awtserver-", kwargs["input"])
        self.assertEqual(kwargs["timeout"], 20)
        self.now += 61
        self.assertEqual(self.submit()["submission_state"], "no_pending_event")
        self.run.assert_called_once()
        listing = queue.list_pending(self.directory)
        self.assertEqual(listing["pending_count"], 0)
        self.assertEqual(listing["submission_counts"], {"submitted": 1})

    def test_cooldown_and_distinct_pending_event(self):
        self.enqueue()
        self.enqueue("b"*32)
        self.submit()
        self.assertEqual(self.submit()["submission_state"], "cooldown")
        self.now += 60
        self.assertEqual(self.submit()["event_id"], "b"*32)
        self.assertEqual(self.run.call_count, 2)

    def test_failed_or_timed_out_submission_not_replayed(self):
        self.enqueue()
        self.run.side_effect = subprocess.TimeoutExpired("sendmail", 20)
        self.assertEqual(self.submit()["submission_state"], "uncertain")
        self.now += 60
        self.assertEqual(self.submit()["submission_state"], "no_pending_event")
        self.assertEqual(queue.list_pending(self.directory)["submission_counts"], {"uncertain": 1})
        self.run.assert_called_once()

    def test_interrupted_claim_blocks_next_send(self):
        self.enqueue()
        state, _ = mail.claim(self.directory)
        self.assertEqual(state, "claimed")
        self.now += 3600
        self.assertEqual(self.submit()["submission_state"], "submission_needs_review")
        self.run.assert_not_called()

    def test_completion_write_failure_preserves_claim(self):
        self.enqueue()
        with patch.object(mail, "finish", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.submit()
        self.now += 60
        self.assertEqual(self.submit()["submission_state"], "submission_needs_review")
        self.run.assert_called_once()

    def test_changed_recipient_no_send(self):
        self.enqueue()
        self.read_policy.side_effect = ["operator@example.invalid", "other@example.invalid"]
        self.assertEqual(self.submit()["submission_state"], "uncertain")
        self.run.assert_not_called()

    def test_missing_policy_does_not_claim(self):
        self.enqueue()
        self.read_policy.side_effect = OSError("private")
        with self.assertRaises(OSError):
            self.submit()
        self.assertEqual(queue.list_pending(self.directory)["pending_count"], 1)
        self.run.assert_not_called()

    def test_v1_upgrade_preserves_pending_event(self):
        path = self.directory / queue.DB_NAME
        with closing(sqlite3.connect(path)) as db:
            for statement in queue.V1_SCHEMA:
                db.execute(statement)
            db.execute(f"PRAGMA application_id={queue.APP_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO outbox VALUES (?,?,?,?,?)",
                       ("a"*32, self.now, "overdue_completion", self.now-600, self.now-300))
            db.commit()
        path.chmod(0o600)
        self.assertEqual(queue.list_pending(self.directory)["pending_count"], 1)
        self.assertEqual(self.submit()["submission_state"], "submitted")
        self.assertEqual(queue.list_pending(self.directory)["submission_counts"], {"submitted": 1})


class GuardTests(unittest.TestCase):
    def test_refuse_root_omv_and_unconfirmed(self):
        for uid, confirmed, omv in ((0, True, False), (1234, False, False), (1234, True, True)):
            with patch.object(mail.os, "geteuid", return_value=uid), \
                    patch.object(mail.awtserver, "parse_os_release", return_value={"ID":"debian","VERSION_ID":"13"}), \
                    patch.object(mail.awtserver, "omv_present", return_value=omv), \
                    patch.object(mail.subprocess, "run") as run:
                with self.assertRaises(ValueError):
                    mail.guard(confirmed)
                run.assert_not_called()

    def test_recipient_injection_refused(self):
        for recipient in ("a@example.invalid\nBcc: b@example.invalid", "-t@example.invalid",
                          "a@example.invalid,b@example.invalid", ""):
            with patch.object(mail.native, "read_snapshot_data",
                              return_value={"schema_version":1,"recipient":recipient}):
                with self.assertRaises(ValueError):
                    mail.read_policy()


if __name__ == "__main__":
    unittest.main()

