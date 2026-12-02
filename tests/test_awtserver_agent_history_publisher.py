"""History publication selection, isolation and non-destructive refusal."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "awtserver"))
import awtserver_agent_history_publisher as publisher
import awtserver_agent_readonly as readonly


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.now = int(time.time())
        self.alert = dict(event_id="a"*32, kind="unit_failed", target="app.service",
                          observed_at=self.now-1, delivery_state="submitted")
        self.policy = {"schema_version":1, "service":[],
                       "alerts":[{"kind":"unit_failed","target":"app.service"}]}

    def value(self, rows, stamp=None):
        return dict(schema_version=1, captured_at_epoch=self.now if stamp is None else stamp,
                    entries=rows, more=False)

    def test_exact_enrollment_and_filtered_projection(self):
        policy = publisher.validate_policy(self.policy)
        other = self.alert | {"event_id":"b"*32, "target":"other.service"}
        value = publisher.select_snapshot(self.value([self.alert, other]), "alerts",
                                          policy["alerts"], self.now)
        self.assertEqual(value["entries"], [self.alert])
        self.assertTrue(value["more"])
        self.assertNotIn("other.service", repr(value))

    def test_invalid_selection_and_unreviewed_fields(self):
        for bad in (self.policy | {"command": "private sentinel"},
                    self.policy | {"alerts": [{"kind":"unit_failed","target":"/private/path"}]},
                    self.policy | {"alerts": self.policy["alerts"]*2},
                    self.policy | {"alerts": []},
                    self.policy | {"service": [{"unit":"app.service","dependency_unit":"app.service"}]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                publisher.validate_policy(bad)
        for value in (self.value([self.alert | {"raw": "private sentinel"}]),
                      self.value([self.alert], self.now-61), self.value([self.alert], self.now+1)):
            with self.assertRaises(ValueError):
                publisher.select_snapshot(value, "alerts", {("unit_failed", "app.service")}, self.now)

    def test_source_failure_and_policy_change_do_not_publish(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(publisher, "DIRECTORY", Path(tmp)), \
                patch.object(publisher, "guard", return_value=(2000,2000)), \
                patch.object(publisher, "dedicated_identity", return_value=(2001,2001)), \
                patch.object(publisher, "read_policy", side_effect=[
                    publisher.validate_policy(self.policy), publisher.validate_policy(self.policy),
                    {"service": frozenset(), "alerts": frozenset()}]), \
                patch.object(publisher, "run_export", return_value=self.value([self.alert])), \
                patch.object(publisher, "publish_snapshot") as write:
            report = publisher.run(True)
        self.assertEqual(report["sources"]["alerts"], "publication_refused")
        write.assert_not_called()

    def test_distinct_identities_required(self):
        with patch.object(publisher, "guard", return_value=(2000,2000)), \
                patch.object(publisher, "dedicated_identity", return_value=(2000,2001)), \
                patch.object(publisher, "read_policy", return_value=publisher.validate_policy(self.policy)), \
                patch.object(publisher, "run_export") as export:
            with self.assertRaises(ValueError):
                publisher.run(True)
        export.assert_not_called()

    def test_fixed_unprivileged_bounded_export(self):
        def fake_run(args, **kwargs):
            self.assertEqual(args[:4], ["/usr/bin/python3", "-I", "-B", "-c"])
            self.assertEqual(kwargs["user"], 2001)
            self.assertEqual(kwargs["group"], 2001)
            self.assertEqual(kwargs["extra_groups"], [])
            self.assertEqual(kwargs["timeout"], 15)
            self.assertIn("resource.setrlimit", args[4])
            self.assertIn("awtserver_agent_notifications", args[4])
            kwargs["stdout"].write(b'{"schema_version":1}')
        with patch.object(publisher, "exact_directory"), \
                patch.object(publisher.subprocess, "run", side_effect=fake_run):
            self.assertEqual(publisher.run_export("alerts", (2001,2001)), {"schema_version":1})

    def test_foreign_symlink_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            foreign = directory / "foreign"
            foreign.write_bytes(b"private sentinel")
            target = directory / "notification-history.json"
            target.symlink_to(foreign)
            with patch.object(publisher, "DIRECTORY", directory), \
                    patch.dict(publisher.SOURCES, {"alerts": ("unused", directory, "unused", target)}):
                with self.assertRaises(ValueError):
                    publisher.publish_snapshot(self.value([self.alert]), "alerts", os.getegid())
            self.assertEqual(foreign.read_bytes(), b"private sentinel")
            self.assertTrue(target.is_symlink())


if __name__ == "__main__":
    unittest.main()
